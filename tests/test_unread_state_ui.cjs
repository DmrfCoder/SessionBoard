'use strict';

const assert = require('node:assert/strict');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy} = require('./harness/frontend.cjs');

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add(...names) { for (const n of names) set.add(n); },
    remove(...names) { for (const n of names) set.delete(n); },
    toggle(name, force) {
      if (force === undefined) {
        if (set.has(name)) { set.delete(name); return false; }
        set.add(name); return true;
      }
      if (force) set.add(name); else set.delete(name);
      return !!force;
    },
    contains(name) { return set.has(name); },
  };
}

function makeEl(id = '', classes = []) {
  const listeners = new Map();
  const attributes = new Map();
  return {
    id,
    hidden: false,
    checked: false,
    value: '',
    textContent: '',
    title: '',
    scrollTop: 0,
    dataset: {},
    classList: makeClassList(classes),
    className: classes.join(' '),
    children: [],
    append(...children) { this.children.push(...children); },
    insertBefore(child, reference) {
      if (!reference) this.append(child);
      else this.children.splice(this.children.indexOf(reference), 0, child);
    },
    replaceChildren(...children) { this.children = children; },
    querySelector(selector) {
      const className = selector.split('.')[1];
      for (const child of this.children) {
        if (className && child.className.split(/\s+/).includes(className)) return child;
        const match = child.querySelector(selector);
        if (match) return match;
      }
      return null;
    },
    setAttribute(name, value) { attributes.set(name, value); },
    getAttribute(name) { return attributes.get(name); },
    addEventListener(name, callback) { listeners.set(name, callback); },
    dispatch(name) { listeners.get(name)?.({}); },
    click() { listeners.get('click')?.({preventDefault() {}, stopPropagation() {}}); },
    focus() {},
  };
}

function createBoardHarness({
  initialTasks = [],
  mobile = false,
  mobileDetail = false,
  visibilityState = 'visible',
  pathname = '/',
  search = '',
  fetchHandler,
} = {}) {
  const els = new Map();
  const getEl = (id) => {
    if (!els.has(id)) {
      const classes = id === 'shell' && mobileDetail ? ['mobile-detail'] : [];
      els.set(id, makeEl(id, classes));
    }
    return els.get(id);
  };
  const docListeners = {};
  const winListeners = {};
  const readPosts = [];
  const viewedPosts = [];
  const messageGets = [];
  const renderListCalls = [];

  const scope = {
    AbortController, setTimeout, clearTimeout, Date, Math, Number, String, Array, JSON, Map, Set, Object, Promise, Error,
    URLSearchParams, encodeURIComponent,
    URL: {revokeObjectURL() {}},
    boardBase: '',
    boardPath: (p) => p,
    idPattern: /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/,
    $: getEl,
    list: getEl('list'),
    messages: getEl('messages'),
    location: {pathname, search},
    history: {
      state: null,
      length: 1,
      replaceState(st, _t, url) {
        this.state = st;
        const [p, q = ''] = String(url || '/').split('?');
        scope.location.pathname = p;
        scope.location.search = q ? '?' + q : '';
      },
      pushState(st, _t, url) {
        this.length++;
        this.replaceState(st, _t, url);
      },
    },
    matchMedia: (query) => {
      if (query.includes('max-width:760px')) return {matches: mobile};
      if (query.includes('min-width:761px')) return {matches: !mobile};
      return {matches: false};
    },
    isMobileLayout: () => mobile,
    isListVisible: () => !mobile || !getEl('shell').classList.contains('mobile-detail'),
    savedListScrollTop: 0,
    listScrollFrame: 0,
    restoringListScroll: false,
    saveListScroll() {},
    cancelAnimationFrame() {},
    requestAnimationFrame: () => 0,
    localStorage: {getItem: () => null, setItem() {}, removeItem() {}},
    document: {
      visibilityState,
      addEventListener(name, fn) { docListeners[name] = fn; },
    },
    addEventListener(name, fn) { winListeners[name] = fn; },
    conversationScroller: {reset() {}, beforeRender() {}, afterRender() {}},
    messageNodes: new Map(),
    promptDrafts: {load: () => '', save() {}},
    optimisticBySession: new Map(),
    optimisticItems(id) {
      if (!scope.optimisticBySession.has(id)) scope.optimisticBySession.set(id, []);
      return scope.optimisticBySession.get(id);
    },
    landedCount: () => 0,
    clearPendingPhotos() {},
    schedulePromptResize() {},
    endDraft() { scope.draft = null; },
    empty: (text) => ({text}),
    selectedProvider: () => {
      const t = scope.tasks.find((x) => x.session_id === scope.selected);
      return t?.provider || 'codex';
    },
    renderList() {
      renderListCalls.push(scope.tasks.map((t) => ({id: t.session_id, unread: !!t.unread})));
    },
    renderConversation() { scope.conversationRenders++; },
    conversationRenders: 0,
    showTask() {},
    renderQuestions() {},
    refreshFollowup: async () => {},
    refreshQuestions: async () => {},
    refreshConfirmation: async () => {},
    selectionGeneration: 0,
    tasks: initialTasks,
    selected: null,
    shownRevision: -1,
    renderedCount: 0,
    lastWasProcess: false,
    lastSelectedRunning: null,
    listSignature: '',
    followup: null,
    busy: false,
    pendingRead: false,
    antigravityStatus: null,
    transportSwitching: false,
    serverMessages: [],
    quote: null,
    interruptBusy: false,
    interruptNotice: '',
    confirmationBySession: new Map(),
    pendingPhotos: [],
    readingIds: new Set(),
    finalOnlyKey: 'codex-session-board-final-only:',
    finalOnly: false,
    shownStamp: null,
    messagesAbort: null,
    messagesBusy: null,
    messagesAgain: false,
    fullReload: false,
    syncFailed: false,
    staleSince: 0,
    lastMessagesAt: 0,
    refreshBusy: null,
    refreshAgain: false,
    liveEvents: false,
    pollTimer: null,
    kickTimer: null,
    eventSource: null,
    prefetching: false,
    chosenModel: '',
    chosenEffort: '',
    settingsSignature: '',
    questionGroups: [],
    questionSignature: '',
    questionConnected: false,
    questionLoading: false,
    draft: null,
    backPending: false,
    backFallbackTimer: 0,
    fetch: async (url, options = {}) => {
      const method = (options.method || 'GET').toUpperCase();
      if (method === 'POST' && /\/api\/sessions\/[^/]+\/read$/.test(url)) {
        readPosts.push(url);
      }
      if (method === 'POST' && /\/api\/sessions\/[^/]+\/viewed$/.test(url)) {
        viewedPosts.push({url, body: options.body});
      }
      if (method === 'GET' && /\/api\/sessions\/[^/]+\/messages/.test(url)) {
        messageGets.push(url);
      }
      if (fetchHandler) {
        return await fetchHandler(url, options);
      }
      return {ok: true, status: 200, text: async () => '{}', json: async () => ({})};
    },
  };

  vm.createContext(scope);
  vm.runInContext(legacy(
    'api.js',
    'message-cache.js',
    'conversation.js',
    'sync.js',
    'live-updates.js',
    'refresh.js',
    'navigation.js',
  ), scope);
  scope.renderConversation = () => { scope.conversationRenders++; };
  scope.messageCache = scope.createMessageCache(null, 30);

  return {scope, getEl, docListeners, winListeners, readPosts, viewedPosts, messageGets, renderListCalls};
}

const SID_A = '11111111-1111-4111-8111-111111111111';
const SID_B = '22222222-2222-4222-8222-222222222222';
const tick = () => new Promise((r) => setTimeout(r, 0));

function recentFinishedHarness(storage=new Map()){
  const scope={tasks:[],listSignature:'',localStorage:{getItem:key=>storage.get(key)??null,setItem:(key,value)=>storage.set(key,value)},Intl};
  vm.createContext(scope);
  vm.runInContext(legacy('task-row.js','task-list.js')+'\nthis.recent=runningRecentFinished;this.seen=seenRunningInView;',scope);
  return scope;
}

test('自动推进不进入刚完成，唤醒后的真正终答正常进入',()=>{
  const ctx=recentFinishedHarness();
  for(const progress of [
    {async_watches:[{status:'active'}]},
    {handoff_report_pending:true},{worktree_deploy_running:true},{worktree_conflict_running:true},
    {deploy_callback:{state:'armed',batch_state:'started'}},
  ]){
    const task={session_id:'auto',status:'running'};
    ctx.tasks=[task];ctx.syncRunningRecentFinished();
    task.status='completed';Object.assign(task,progress);ctx.syncRunningRecentFinished();
    assert.equal(ctx.recent.has('auto'),false);
    assert.equal(ctx.seen.has('auto'),false);
    ctx.tasks=[{session_id:'auto',status:'running',async_watches:[]}];ctx.syncRunningRecentFinished();
    ctx.tasks[0].status='completed';ctx.tasks[0].unread=true;ctx.syncRunningRecentFinished();
    assert.equal(ctx.recent.has('auto'),true);
    ctx.recent.clear();
  }
});

test('刚完成合并时间排序并遵守宿主、群组和搜索筛选', () => {
  const ctx=recentFinishedHarness();
  ctx.tasks=[
    {session_id:'transient', provider:'claude', group_id:'team', title:'查询 A', status:'completed'},
    {session_id:'persisted', provider:'claude', group_id:'team', title:'查询 B', status:'completed', unread:true, last_activity_at:20},
    {session_id:'hidden-host', group_id:'team', title:'查询 C', status:'completed', unread:true},
    {session_id:'hidden-group', provider:'claude', group_id:'other', title:'查询 D', status:'completed', unread:true},
    {session_id:'hidden-search', provider:'claude', group_id:'team', title:'无关任务', status:'completed', unread:true},
    {session_id:'running', provider:'claude', group_id:'team', title:'查询 E', status:'running', unread:true},
  ];
  ctx.recent.set('transient',19000);
  vm.runInContext("statusFilter='running';hostFilter='claude';listMode='group';selectedGroupId='team';taskSearchQuery='查询'",ctx);
  assert.deepEqual(Array.from(ctx.visibleRunningRecentFinished(),task=>task.session_id),['persisted','transient']);
  ctx.recent.set('transient',21000);
  assert.deepEqual(Array.from(ctx.visibleRunningRecentFinished(),task=>task.session_id),['transient','persisted']);
});

test('下一拍发现活跃守望会清掉暂时误入的刚完成',()=>{
  const ctx=recentFinishedHarness();
  const task={session_id:'race',status:'running'};
  ctx.tasks=[task];ctx.syncRunningRecentFinished();
  task.status='completed';ctx.syncRunningRecentFinished();assert.equal(ctx.recent.has('race'),true);
  task.async_watches=[{status:'active'}];ctx.syncRunningRecentFinished();assert.equal(ctx.recent.has('race'),false);
});

test('报错、审批与提问覆盖静默，暂停守望仍可显示未读',()=>{
  const ctx=recentFinishedHarness();
  for(const human of [{last_error:'失败'},{needs_input:true},{needs_approval:true}]){
    const task={session_id:'human',status:'running',async_watches:[{status:'active'}]};
    ctx.tasks=[task];ctx.syncRunningRecentFinished();Object.assign(task,human);
    if(human.last_error)task.status='completed';
    assert.equal(ctx.isNonTerminalAutoProgress(task),false);
    ctx.syncRunningRecentFinished();assert.equal(ctx.recent.has('human'),false);
    ctx.recent.clear();
  }
  const paused={session_id:'paused',status:'completed',async_watches:[{status:'paused_error'}],unread:true};
  assert.equal(ctx.isNonTerminalAutoProgress(paused),false);
  assert.equal(ctx.matchesStatusFilter(paused),true);
});

test('守望中的未读回复进入刚完成，已读后仍在运行中',()=>{
  const ctx=recentFinishedHarness();
  const watch={status:'active'};
  const task={session_id:'watch',status:'completed',async_watches:[watch],unread:true,last_error:'本轮报错'};
  ctx.tasks=[task];
  assert.equal(ctx.isNonTerminalAutoProgress(task),false);
  assert.equal(ctx.isRunningListTask(task),true);
  vm.runInContext("statusFilter='running'",ctx);
  assert.equal(ctx.visibleTasks().length,1);
  assert.equal(ctx.visibleRunningRecentFinished()[0],task);
  assert.equal(ctx.recent.size,0);
  assert.equal(ctx.runningStaleSeconds(task,Date.now()+3600000),0);
  assert.equal(task.status,'completed');

  task.unread=false;
  assert.equal(ctx.visibleRunningRecentFinished().length,0);
  assert.equal(ctx.visibleTasks()[0],task);
  assert.equal(ctx.isRunningListTask(task),true);
  for(const status of ['paused','paused_error','completed']){
    watch.status=status;
    assert.equal(ctx.isRunningListTask(task),false,status);
  }
  task.async_watches=[];
  assert.equal(ctx.isRunningListTask(task),false);
  vm.runInContext("statusFilter='pending'",ctx);
  for(const pending of [{needs_approval:true},{awaiting:'question'}]){
    const blocked={...task,...pending,async_watches:[{status:'active'}]};
    assert.equal(ctx.matchesStatusFilter(blocked),true);
    assert.equal(ctx.isRunningListTask(blocked),false);
  }
});

test('活跃守望期间追问报错后，由持久化未读归入刚完成',()=>{
  const ctx=recentFinishedHarness();
  const task={session_id:'watch-error',status:'running',async_watches:[{status:'active'}]};
  ctx.tasks=[task];
  ctx.syncRunningRecentFinished();
  Object.assign(task,{status:'completed',unread:true,last_error:'本轮报错'});
  ctx.syncRunningRecentFinished();
  assert.equal(ctx.recent.has(task.session_id),false);
  assert.equal(ctx.seen.has(task.session_id),false);
  vm.runInContext("statusFilter='running'",ctx);
  assert.equal(ctx.visibleRunningRecentFinished()[0],task);
});

test('state.js declares readingIds as a Set', () => {
  const ctx = {
    Map, Set, Intl,
    window: {},
    createConversationScroller: () => ({}),
    conversation: null,
    messages: null,
    createDraftStore: () => ({}),
    idbConversationStore: () => null,
    createMessageCache: () => ({}),
  };
  vm.createContext(ctx);
  vm.runInContext(legacy('state.js') + '\nthis.__readingIds = typeof readingIds !== "undefined" ? readingIds : null;', ctx);
  assert.ok(ctx.__readingIds instanceof Set);
});

test('opening a prefetched session preserves unread through an unchanged message response', async () => {
  const sampleMsgs = [{role: 'user', text: 'hello'}, {role: 'assistant', text: 'done', phase: 'final_answer'}];
  const h = createBoardHarness({
    initialTasks: [{session_id: SID_A, provider: 'codex', status: 'completed', unread: true, content_stamp: '100:completed'}],
    fetchHandler: async (url, options = {}) => {
      if (url.includes(`/api/sessions/${SID_A}/messages`)) {
        const body = url.includes('since=2')
          ? {start: 0, messages: sampleMsgs, revision: 5, stamp: '100:completed'}
          : {messages: sampleMsgs, revision: 5, stamp: '100:completed'};
        return {ok: true, status: 200, text: async () => JSON.stringify(body)};
      }
      if (options.method === 'POST' && url === `/api/sessions/${SID_A}/viewed`) {
        return {ok: true, status: 200, text: async () => '{"ok":true}'};
      }
      throw new Error(`Unexpected fetch: ${url}`);
    },
  });

  await h.scope.prefetchConversations();
  const cached = h.scope.messageCache.peek(SID_A);
  assert.equal(cached?.revision, 5);
  assert.equal(h.readPosts.length, 0);

  h.scope.navigateToTask(SID_A, true);
  await tick();
  await h.scope.messagesBusy;
  await tick();

  assert.deepEqual(h.readPosts, []);
  assert.deepEqual(h.viewedPosts, [{url: `/api/sessions/${SID_A}/viewed`, body: JSON.stringify({content_stamp:'100:completed'})}]);
  assert.equal(h.scope.tasks[0].unread_viewed, true);
  assert.equal(h.scope.tasks[0].unread, true);
  assert.equal(h.scope.pendingRead, false);
});

test('a turn completing in the open conversation stays unread', async () => {
  const turnMsgs = [{role: 'user', text: 'run task'}, {role: 'assistant', text: 'finished', phase: 'final_answer'}];
  const h = createBoardHarness({
    initialTasks: [{session_id: SID_A, provider: 'antigravity', status: 'running', unread: false, content_stamp: '50:running'}],
    fetchHandler: async (url, options = {}) => {
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) {
        return {ok: true, status: 200, text: async () => JSON.stringify({sessions: [{session_id: SID_A, provider: 'antigravity', status: 'completed', unread: true, content_stamp: '100:completed'}]})};
      }
      if (url.includes(`/api/sessions/${SID_A}/messages`)) {
        return {ok: true, status: 200, text: async () => JSON.stringify({messages: turnMsgs, revision: 5, stamp: '100:completed'})};
      }
      if (options.method === 'POST' && url === `/api/sessions/${SID_A}/read`) {
        return {ok: true, status: 200, text: async () => '{"ok":true}'};
      }
      throw new Error(`Unexpected fetch: ${url}`);
    },
  });

  h.scope.selected = SID_A;
  h.scope.shownRevision = 2;
  h.scope.shownStamp = '50:running';
  h.scope.serverMessages = [{role: 'user', text: 'run task'}];
  h.scope.pendingRead = false;

  await h.scope.refreshOnce();
  await tick();

  assert.deepEqual(h.readPosts, []);
  assert.equal(h.scope.tasks[0].unread, true);
});

test('resuming a hidden tab preserves the newly completed unread session', async (t) => {
  const turnMsgs = [{role: 'user', text: 'q'}, {role: 'assistant', text: 'a', phase: 'final_answer'}];
  const h = createBoardHarness({
    visibilityState: 'hidden',
    initialTasks: [{session_id: SID_A, provider: 'claude', status: 'running', unread: false, content_stamp: '50:running'}],
    fetchHandler: async (url, options = {}) => {
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) {
        return {ok: true, status: 200, text: async () => JSON.stringify({sessions: [{session_id: SID_A, provider: 'claude', status: 'completed', unread: true, content_stamp: '100:completed'}]})};
      }
      if (url.includes(`/api/sessions/${SID_A}/messages`)) {
        return {ok: true, status: 200, text: async () => JSON.stringify({messages: turnMsgs, revision: 5, stamp: '100:completed'})};
      }
      if (options.method === 'POST' && url === `/api/sessions/${SID_A}/read`) {
        return {ok: true, status: 200, text: async () => '{"ok":true}'};
      }
      throw new Error(`Unexpected fetch: ${url}`);
    },
  });

  h.scope.selected = SID_A;
  t.after(() => h.scope.pauseLiveUpdates());
  h.scope.shownRevision = 2;
  h.scope.shownStamp = '50:running';
  h.scope.serverMessages = [{role: 'user', text: 'q'}];

  await h.scope.refresh();
  assert.deepEqual(h.readPosts, []);
  assert.deepEqual(h.messageGets, []);
  assert.equal(h.scope.tasks[0].status, 'running');

  h.scope.document.visibilityState = 'visible';
  await h.scope.resume();
  await h.scope.refreshBusy;
  await tick();

  assert.deepEqual(h.readPosts, []);
  assert.equal(h.scope.tasks[0].unread, true);
});

test('opening an unread mobile detail preserves unread', async () => {
  const h = createBoardHarness({
    mobile: true,
    mobileDetail: false,
    initialTasks: [{session_id: SID_A, provider: 'codex', status: 'completed', unread: true, content_stamp: '100:completed'}],
    fetchHandler: async (url) => {
      if (url.includes(`/api/sessions/${SID_A}/messages`)) {
        return {ok: true, status: 200, text: async () => JSON.stringify({messages: [], revision: 5, stamp: '100:completed'})};
      }
      throw new Error(`Unexpected fetch: ${url}`);
    },
  });

  h.scope.selected = SID_A;
  h.scope.shownRevision = 5;
  h.scope.shownStamp = '100:completed';

  h.scope.pendingRead = true;
  h.scope.maybeMarkSelectedRead();
  assert.equal(h.scope.pendingRead, false);
  assert.deepEqual(h.readPosts, []);

  h.scope.navigateToTask(SID_A);
  await h.scope.messagesBusy;
  assert.equal(h.getEl('shell').classList.contains('mobile-detail'), true);
  assert.deepEqual(h.readPosts, []);
  assert.equal(h.scope.tasks[0].unread, true);
});

test('opening a deep link preserves unread when messages arrive before the list', async () => {
  const msgs = [{role: 'user', text: 'hi'}, {role: 'assistant', text: 'ok', phase: 'final_answer'}];
  const h = createBoardHarness({
    initialTasks: [],
    pathname: '/',
    search: `?task=${SID_A}`,
    fetchHandler: async (url, options = {}) => {
      if (url.includes(`/api/sessions/${SID_A}/messages`)) {
        return {ok: true, status: 200, text: async () => JSON.stringify({messages: msgs, revision: 5, stamp: '100:completed'})};
      }
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) {
        return {ok: true, status: 200, text: async () => JSON.stringify({sessions: [{session_id: SID_A, provider: 'codex', status: 'completed', unread: true, content_stamp: '100:completed'}]})};
      }
      if (options.method === 'POST' && url === `/api/sessions/${SID_A}/viewed`) {
        return {ok: true, status: 200, text: async () => '{"ok":true}'};
      }
      throw new Error(`Unexpected fetch: ${url}`);
    },
  });

  h.scope.initNavigation();
  await tick();
  await h.scope.messagesBusy;
  await tick();
  assert.equal(h.scope.shownRevision, 5);
  assert.equal(h.scope.pendingRead, false);
  assert.deepEqual(h.readPosts, []);

  await h.scope.refreshOnce();
  await tick();
  assert.deepEqual(h.readPosts, []);
  assert.equal(h.scope.pendingRead, false);
  assert.equal(h.scope.tasks[0].unread, true);
  assert.equal(Boolean(h.scope.tasks[0].unread_viewed), true);
  assert.equal(h.viewedPosts.length, 1);
});

test('desktop auto-selection on refresh preserves unread', async () => {
  const msgs = [{role: 'user', text: 'hi'}, {role: 'assistant', text: 'reply', phase: 'final_answer'}];
  const h = createBoardHarness({
    mobile: false,
    initialTasks: [],
    fetchHandler: async (url, options = {}) => {
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) {
        return {ok: true, status: 200, text: async () => JSON.stringify({sessions: [{session_id: SID_A, provider: 'codex', status: 'completed', unread: true, content_stamp: '100:completed'}]})};
      }
      if (url.includes(`/api/sessions/${SID_A}/messages`)) {
        return {ok: true, status: 200, text: async () => JSON.stringify({messages: msgs, revision: 5, stamp: '100:completed'})};
      }
      if (options.method === 'POST' && url === `/api/sessions/${SID_A}/read`) {
        return {ok: true, status: 200, text: async () => '{"ok":true}'};
      }
      throw new Error(`Unexpected fetch: ${url}`);
    },
  });

  await h.scope.refreshOnce();
  await tick();
  if (h.scope.messagesBusy) await h.scope.messagesBusy;
  await tick();

  assert.equal(h.scope.selected, SID_A);
  assert.deepEqual(h.readPosts, []);
  assert.equal(h.scope.tasks[0].unread, true);
  assert.equal(Boolean(h.scope.tasks[0].unread_viewed), false);
  assert.deepEqual(h.viewedPosts, []);
});

test('the status filter survives reload and valid choices take precedence over the legacy archive flag', () => {
  const storage = new Map([['codex-session-board-show-archived', 'true']]);
  const h = recentFinishedHarness(storage);
  h.renderList = () => {};
  assert.equal(vm.runInContext('statusFilter', h), 'archived');
  h.setStatusFilter('unread');
  assert.equal(storage.get('codex-session-board-show-archived'), 'false');
  assert.equal(storage.get('codex-session-board-status-filter'), 'running');

  storage.set('codex-session-board-status-filter', 'unread');
  const reloaded = recentFinishedHarness(storage);
  reloaded.tasks = [{session_id: SID_A, unread: true}, {session_id: SID_B, unread: false}];
  assert.equal(vm.runInContext('statusFilter', reloaded), 'running');
  assert.deepEqual(Array.from(reloaded.visibleRunningRecentFinished(), item => item.session_id), [SID_A]);

  storage.set('codex-session-board-status-filter', 'unknown');
  storage.set('codex-session-board-show-archived', 'true');
  assert.equal(vm.runInContext('statusFilter', recentFinishedHarness(storage)), 'all');
});

test('rendering a migrated filter updates the reload preference', () => {
  const storage = new Map([['codex-session-board-status-filter', 'unread']]);
  const h = recentFinishedHarness(storage);
  Object.assign(h, {
    list: makeEl('list'),
    initialTasksLoaded: false,
    selected: null,
    isListVisible: () => false,
    loadingListNode: () => ({}),
    renderIntegratorDock() {},
    syncContentSearch() {},
    syncRunningRecentFinished() {},
  });
  vm.runInContext('renderList()', h);
  assert.equal(storage.get('codex-session-board-status-filter'), 'running');
  assert.equal(vm.runInContext('statusFilter', recentFinishedHarness(storage)), 'running');
});

test('refreshing a remote board restores the filter after switching to its cold snapshot', async () => {
  const h = createBoardHarness({search: '?peer=office'});
  Object.assign(h.scope, {
    statusFilter: 'running',
    applyUrlPeer: async () => {
      h.scope.statusFilter = 'all';
      return {switched: true};
    },
    setStatusFilter(filter) { h.scope.statusFilter = filter; },
  });
  await h.scope.initNavigation();
  assert.equal(h.scope.statusFilter, 'running');
  assert.deepEqual(h.readPosts, []);
});

function mountDetailReadButton(h) {
  h.scope.$ = (id) => [
    'mark-read-task', 'detail-head', 'composer-area', 'detail-title',
    'detail-id', 'detail-status', 'open-app',
  ].includes(id) ? h.getEl(id) : null;
  Object.assign(h.scope, {
    renderDetailUsage() {},
    renderComposer() {},
  });
  vm.runInContext(legacy('task-view.js', 'ui-polish-bindings.js'), h.scope);
  h.scope.syncTitleEditorUI = () => {};
  h.scope.showTask();
  return h.getEl('mark-read-task');
}

test('守望中的普通回复保留未读标识和手动已读入口，已读后继续守望', async () => {
  const task = {
    session_id: SID_A, provider: 'codex', status: 'completed', unread: true, last_activity_at: 1700000000,
    async_watches: [{status: 'active'}],
    worktree: {status: 'active', branch_name: 'watch-branch', managed_by_tower: true},
  };
  const h = createBoardHarness({initialTasks: [task]});
  const ctx = h.scope;
  vm.runInContext(legacy('task-row.js', 'task-list.js', 'worktree.js'), ctx);
  ctx.renderList = () => {};
  ctx.document.createElement = () => makeEl();
  ctx.hostIcon = () => makeEl();
  ctx.dateTime = new Intl.DateTimeFormat('zh-CN');
  ctx.STALE_RUNNING_SECONDS = 180;
  ctx.setStatusFilter('running');
  const [unreadRow] = ctx.visibleRunningRecentFinished().map(session => ctx.listRow(session,{inRecentFinished:true}));
  assert.ok(unreadRow.querySelector('.unread-dot'));
  assert.equal(unreadRow.querySelector('.async-watch-tag').textContent, '守望中');
  const worktreeRow = unreadRow.querySelector('.task-worktree-row');
  assert.equal(worktreeRow.querySelector('.worktree-badge-text').textContent, 'wt watch-branch');
  assert.equal(worktreeRow.querySelector('.mark-read').textContent, '已读');
  assert.equal(ctx.visibleTasks().length, 1);

  ctx.selected = SID_A;
  ctx.shownRevision = 5;
  task.content_stamp = ctx.shownStamp = 'watch-reply';
  ctx.navigateToTask(SID_A);
  await tick();
  assert.equal(ctx.visibleRunningRecentFinished().length, 1);
  const viewedRow = ctx.listRow(task,{inRecentFinished:true});
  assert.equal(viewedRow.querySelector('.unread-dot'), null);
  assert.equal(viewedRow.querySelector('.task').className, 'task selected');
  assert.ok(viewedRow.querySelector('.mark-read'));
  assert.equal(task.unread, true);
  assert.equal(h.viewedPosts.length, 1);
  const button = mountDetailReadButton(h);
  assert.equal(button.hidden, false);
  assert.deepEqual(h.readPosts, []);
  button.click();
  await tick();
  assert.deepEqual(h.readPosts, [`/api/sessions/${SID_A}/read`]);
  assert.equal(button.hidden, true);
  assert.equal(ctx.visibleRunningRecentFinished().length, 0);
  const [runningRow] = ctx.visibleTasks().map(session => ctx.listRow(session));
  assert.equal(runningRow.querySelector('.async-watch-tag').textContent, '守望中');
  assert.equal(runningRow.querySelector('.unread-dot'), null);
});

test('refresh and cached list retain the viewed dot state, then a new reply restores the dot', async () => {
  let server = {session_id: SID_A, status: 'completed', unread: true, unread_viewed: false, content_stamp: 's1'};
  let completeView;
  const h = createBoardHarness({
    initialTasks: [{...server}],
    fetchHandler: async (url) => {
      if (url.endsWith('/viewed')) return new Promise(resolve => { completeView = resolve; });
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) return {ok: true, text: async () => JSON.stringify({sessions: [server]})};
      return {ok: true, text: async () => JSON.stringify({messages: [], revision: 1, stamp: server.content_stamp})};
    },
  });
  const ctx = h.scope;
  const storage = new Map();
  ctx.boardSnapshotCache = ctx.createBoardSnapshotCache({
    getItem: key => storage.get(key),
    setItem: (key,value) => storage.set(key,value),
  });
  ctx.select(SID_A);
  await ctx.messagesBusy;
  assert.equal(ctx.tasks[0].unread_viewed, false);
  assert.deepEqual(h.viewedPosts, []);
  ctx.navigateToTask(SID_A);
  assert.equal(ctx.tasks[0].unread_viewed, true);
  assert.equal(ctx.boardSnapshotCache.load('').tasks[0].unread_viewed, true);

  await ctx.refreshOnce();
  assert.equal(ctx.tasks[0].unread_viewed, true, 'stale list did not bring the dot back');
  server = {...server, unread_viewed: true};
  completeView({ok: true, status: 200});
  await ctx.refreshOnce();
  assert.equal(ctx.tasks[0].unread, true);
  assert.equal(ctx.tasks[0].unread_viewed, true);

  server = {...server, content_stamp: 's2', unread_viewed: false};
  await ctx.refreshOnce();
  assert.equal(ctx.tasks[0].unread, true);
  assert.equal(ctx.tasks[0].unread_viewed, false);
  assert.deepEqual(h.readPosts, []);
});

test('a legacy peer can reject viewed without restoring the dot or marking the session read', async () => {
  const task = {session_id: SID_A, status: 'completed', unread: true, content_stamp: 'legacy'};
  const h = createBoardHarness({initialTasks: [{...task}], fetchHandler: async (url) => {
    if (url.endsWith('/viewed')) return {ok: false, status: 404};
    return {ok: true, text: async () => JSON.stringify({messages: [], revision: 1, stamp: 'legacy'})};
  }});
  const ctx = h.scope;
  const notices = [];
  ctx.reportSessionMutationError = (message) => notices.push(message);
  ctx.navigateToTask(SID_A);
  await tick();
  ctx.tasks = ctx.applyMarkedReadStamps([{...task}], undefined, true, Date.now()+10000);
  assert.equal(ctx.tasks[0].unread, true);
  assert.equal(ctx.tasks[0].unread_viewed, true);
  assert.equal(ctx.applyMarkedReadStamps([{...task,content_stamp:'new'}])[0].unread_viewed, undefined);
  assert.equal(h.viewedPosts.length, 1);
  assert.deepEqual(h.readPosts, []);
  assert.deepEqual(notices, []);
});

test('全部已读同时清除已看过和未看过的刚完成会话', async () => {
  const h = createBoardHarness({
    initialTasks: [
      {session_id: SID_A, status:'completed', unread:true, unread_viewed:true},
      {session_id: SID_B, status:'completed', unread:true, unread_viewed:false},
    ],
  });
  const ctx = h.scope;
  vm.runInContext(legacy('task-row.js', 'task-list.js'), ctx);
  ctx.renderList = () => {};
  ctx.setStatusFilter('running');
  assert.equal(ctx.visibleRunningRecentFinished().length, 2);
  await ctx.clearRunningRecentFinished(makeEl());
  assert.deepEqual(h.readPosts, [`/api/sessions/${SID_A}/read`, `/api/sessions/${SID_B}/read`]);
  assert.equal(ctx.visibleRunningRecentFinished().length, 0);
  assert.equal(ctx.tasks[0].unread_viewed, false);
});

test('the detail button follows unread, request progress and rollback, and only its click sends a read', async () => {
  let resolveRead;
  const h = createBoardHarness({
    initialTasks: [{session_id: SID_A, provider: 'codex', status: 'completed', unread: true}],
    fetchHandler: async () => new Promise((resolve) => { resolveRead = resolve; }),
  });
  Object.assign(h.scope, {
    selected: SID_A,
    taskStatusLabel: () => '已完成',
    runningRecentFinished: new Map(),
  });
  const button = mountDetailReadButton(h);
  assert.equal(button.hidden, false);
  assert.equal(button.disabled, false);
  assert.deepEqual(h.readPosts, []);

  button.click();
  assert.equal(button.hidden, true);
  assert.equal(button.disabled, true);
  assert.equal(button.getAttribute('aria-busy'), 'true');
  assert.deepEqual(h.readPosts, [`/api/sessions/${SID_A}/read`]);

  resolveRead({ok: false, status: 500});
  await tick();
  assert.equal(button.hidden, false);
  assert.equal(button.disabled, false);
  assert.equal(button.getAttribute('aria-busy'), 'false');

  button.click();
  resolveRead({ok: true});
  await tick();
  assert.equal(button.hidden, true);
  assert.equal(button.disabled, false);
  assert.equal(h.scope.tasks[0].unread, false);

  h.scope.tasks[0].unread = true;
  h.scope.isShareGuest = () => true;
  h.scope.showTask();
  assert.equal(button.hidden, true);
  button.click();
  assert.equal(h.readPosts.length, 2);
});

test('manual markRead is optimistic, deduplicates in-flight calls, prevents refreshOnce flicker, and restores unread on failure', async () => {
  let resolveReadA;
  const h = createBoardHarness({
    initialTasks: [
      {session_id: SID_A, provider: 'codex', status: 'completed', unread: true, content_stamp: '100:completed'},
      {session_id: SID_B, provider: 'claude', status: 'completed', unread: true, content_stamp: '200:completed'},
    ],
    fetchHandler: async (url, options = {}) => {
      if (options.method === 'POST' && url === `/api/sessions/${SID_A}/read`) {
        return await new Promise((resolve) => { resolveReadA = resolve; });
      }
      if (options.method === 'POST' && url === `/api/sessions/${SID_B}/read`) {
        return {ok: false, status: 500, text: async () => '{"error":"boom"}'};
      }
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) {
        return {ok: true, status: 200, text: async () => JSON.stringify({sessions: [{session_id: SID_A, provider: 'codex', status: 'completed', unread: true, content_stamp: '100:completed'}, {session_id: SID_B, provider: 'claude', status: 'completed', unread: true, content_stamp: '200:completed'}]})};
      }
      if (url.includes('/messages')) {
        return {ok: true, status: 200, text: async () => JSON.stringify({messages: [], revision: 1, stamp: '100:completed'})};
      }
      throw new Error(`Unexpected fetch: ${url}`);
    },
  });

  h.scope.selected = SID_A;
  h.scope.shownRevision = 1;
  h.scope.shownStamp = '100:completed';

  const p1 = h.scope.markRead(SID_A);
  assert.equal(h.scope.tasks[0].unread, false);
  assert.ok(h.renderListCalls.length >= 1);

  const p2 = h.scope.markRead(SID_A);
  assert.equal(h.readPosts.length, 1);

  await h.scope.refreshOnce();
  assert.equal(h.scope.tasks[0].unread, false);

  resolveReadA({ok: true, status: 200, text: async () => '{"ok":true}'});
  await Promise.all([p1, p2]);
  assert.equal(h.scope.tasks[0].unread, false);
  assert.equal(h.scope.readingIds.has(SID_A), false);

  const rendersBeforeFail = h.renderListCalls.length;
  await h.scope.markRead(SID_B);
  assert.equal(h.scope.tasks[1].unread, true);
  assert.ok(h.renderListCalls.length >= rendersBeforeFail + 2);
});

test('Browser tab badge dynamically updates SVG favicon red badge (1..9, 9+) and document.title, resetting at 0', async () => {
  const path = require('node:path');
  const {pathToFileURL} = require('node:url');
  const {
    buildTowerFaviconDataUri,
    countAttentionTasks,
    createTabBadge,
  } = await import(pathToFileURL(path.join(__dirname, '..', 'web/src/tab-badge.js')).href);

  const headLinks = [];
  const doc = {
    title: 'Tower',
    createElement(tag) {
      const attrs = new Map();
      return {
        tagName: String(tag).toUpperCase(),
        rel: '',
        type: '',
        href: '',
        setAttribute(k, v) { attrs.set(k, String(v)); this[k] = String(v); },
        getAttribute(k) { return attrs.has(k) ? attrs.get(k) : (this[k] || null); },
      };
    },
    head: {
      children: headLinks,
      append(node) { headLinks.push(node); },
    },
  };

  const badge = createTabBadge({document: doc, basePath: '/tower'});
  badge.mount();
  assert.equal(doc.title, 'Tower');
  const svgIcon = headLinks.find((l) => l.getAttribute('type') === 'image/svg+xml');
  assert.ok(svgIcon && svgIcon.href === buildTowerFaviconDataUri(0));
  assert.equal(decodeURIComponent(svgIcon.href).includes('#ef4444'), false);

  // 2 unread + 1 pending approval + 1 archived unread (ignored) => count = 3
  const sampleTasks = [
    {session_id: '1', unread: true, board_archived: false},
    {session_id: '2', unread: true, board_archived: false},
    {session_id: '3', unread: false, needs_approval: true, board_archived: false},
    {session_id: '4', unread: true, board_archived: true},
  ];
  assert.equal(countAttentionTasks(sampleTasks), 3);
  badge.syncFromTasks(sampleTasks);
  assert.equal(doc.title, '(3) Tower');
  const decoded3 = decodeURIComponent(svgIcon.href);
  assert.ok(decoded3.includes('#ef4444'));
  assert.ok(decoded3.includes('>3</text>'));

  // 12 unread => icon shows "9+", title shows "(12) Tower"
  badge.setCount(12);
  assert.equal(doc.title, '(12) Tower');
  assert.ok(decodeURIComponent(svgIcon.href).includes('>9+</text>'));

  // All read => resets to clean Tower icon and title
  badge.setCount(0);
  assert.equal(doc.title, 'Tower');
  assert.equal(svgIcon.href, buildTowerFaviconDataUri(0));

  // Mobile viewport shows the active session name cleanly in document.title even when other tasks are unread
  let isMobile = true;
  let mqChange = null;
  const mobileWin = {
    matchMedia: () => ({
      get matches() { return isMobile; },
      addEventListener: (ev, fn) => { if (ev === 'change') mqChange = fn; },
    }),
  };
  const mobileBadge = createTabBadge({document: doc, window: mobileWin, basePath: '/tower'});
  mobileBadge.mount();
  mobileBadge.setCount(3);
  assert.equal(doc.title, '(3) Tower');
  mobileBadge.setPageTitle('SessionBoard · 多设备绑定与丝滑切换');
  assert.equal(doc.title, 'SessionBoard · 多设备绑定与丝滑切换');
  // Subsequent background list sync must preserve active session title
  mobileBadge.syncFromTasks(sampleTasks);
  assert.equal(doc.title, 'SessionBoard · 多设备绑定与丝滑切换');
  // Desktop viewport formats with unread count + session name + Tower brand
  isMobile = false;
  mqChange?.();
  assert.equal(doc.title, '(3) SessionBoard · 多设备绑定与丝滑切换 · Tower');
  // Returning to list view restores base title
  isMobile = true;
  mqChange?.();
  mobileBadge.setPageTitle('');
  assert.equal(doc.title, '(3) Tower');
  mobileBadge.setCount(0);
  assert.equal(doc.title, 'Tower');
});

test('cross-tab reads update the hidden list and badge locally while visible tabs refresh', async () => {
  const channels = [];
  class FakeBroadcastChannel {
    constructor(name) {
      this.name = name;
      this.onmessage = null;
      channels.push(this);
    }
    postMessage(data) {
      for (const peer of channels) {
        if (peer !== this && peer.name === this.name && typeof peer.onmessage === 'function') {
          peer.onmessage({data});
        }
      }
    }
    unref() {}
  }

  let tabBRendered = 0;
  let tabBRefreshed = 0;
  let tabBAttention = 0;
  const tabBTimers = [];
  const tabBBadges = [];
  const tabBTasks = [{session_id: SID_A, status: 'completed', unread: true, content_stamp: 's1'}];

  const makeCtx = (extra) => {
    const ctx = vm.createContext({
      BroadcastChannel: FakeBroadcastChannel,
      Tatai: {net: {canStream: () => false}, computers: {activeId: () => 'computer'}},
      readingIds: new Set(),
      pollTimer: null,
      kickTimer: null,
      liveEvents: true,
      eventSource: null,
      clearTimeout: () => {},
      setTimeout: (fn, ms) => { extra.onTimeout?.(fn, ms); return 1; },
      Date,
      Array,
      ...extra,
    });
    vm.runInContext(legacy('conversation.js', 'computer-switch.js', 'live-updates.js'), ctx);
    return ctx;
  };

  const tabA = makeCtx({
    tasks: [{session_id: SID_A, status: 'completed', unread: true, content_stamp: 's1'}],
    document: {visibilityState: 'visible'},
    renderList: () => {},
    refresh: async () => {},
    fetch: async () => ({ok: true}),
  });
  const tabB = makeCtx({
    tasks: tabBTasks,
    document: {visibilityState: 'hidden'},
    Tatai: {
      net: {canStream: () => false},
      computers: {
        activeId: () => 'computer',
        list: () => [{id: 'computer', attentionCount: tabBAttention}],
        reportActiveMetrics: ({attention}) => { tabBAttention = attention; },
      },
      tabBadge: {syncFromComputers: ([computer]) => tabBBadges.push(computer.attentionCount)},
    },
    renderList: () => { tabBRendered += 1; },
    refresh: async () => { tabBRefreshed += 1; },
    onTimeout: (fn, ms) => tabBTimers.push({fn, ms}),
  });

  tabA.connectEvents();
  tabB.connectEvents();
  tabB.syncScopedSessionReads();

  tabB.syncActiveComputerMetrics();
  await tabA.markViewed(SID_A);
  assert.equal(tabBTasks[0].unread_viewed, true);
  assert.equal(tabBTasks[0].unread, true);
  assert.deepEqual(tabBBadges, [1]);
  assert.equal(tabBRendered, 1);
  assert.deepEqual(tabBTimers, []);
  assert.equal(await tabA.markRead(SID_A), true);
  assert.equal(tabBTasks[0].unread, false);
  assert.equal(tabBRendered, 2);
  assert.deepEqual(tabBBadges, [1, 0]);
  assert.equal(tabBRefreshed, 0);
  assert.deepEqual(tabBTimers, []);

  tabBTasks.push({session_id: SID_B, unread: true, content_stamp: 's2'});
  tabA.broadcastSessionRead(SID_B, 's2');
  assert.equal(tabBTasks[1].unread, false);
  assert.equal(tabBRendered, 3);
  assert.equal(tabBRefreshed, 0);

  tabBTasks[1].unread = true;
  tabB.document.visibilityState = 'visible';
  tabA.broadcastSessionRead(SID_B, 's2');
  assert.equal(tabBTasks[1].unread, false);
  assert.equal(tabBRendered, 4);
  assert.deepEqual(tabBTimers.map(({ms}) => ms), [120]);
  await tabBTimers[0].fn();
  assert.equal(tabBRefreshed, 1);
});

function viewedRegressionHarness({mobile=false,initial,response}={}){
  let server={session_id:SID_A,provider:'codex',status:'completed',unread:true,unread_viewed:false,content_stamp:'s1',last_activity_at:10,...initial};
  let stamp=server.content_stamp;
  const h=createBoardHarness({mobile,initialTasks:[{...server}],fetchHandler:async(url,opts={})=>{
    if(url.endsWith('/viewed')){
      if(response)return response({server,opts,setServer:task=>{server=task}});
      server={...server,unread_viewed:true};return {ok:true,status:200,json:async()=>({unread_viewed:true})}
    }
    if(url==='/api/sessions'||url.startsWith('/api/sessions?'))return {ok:true,text:async()=>JSON.stringify({sessions:[server]})};
    return {ok:true,text:async()=>JSON.stringify({messages:[{role:'assistant',text:'reply',phase:'final_answer'}],revision:1,stamp})}
  }});
  return Object.assign(h,{setServer(patch){server={...server,...patch}},setReply(s){stamp=s},server(){return server}})
}
async function openViewed(h,explicit=true){
  h.scope.select(SID_A,false,{explicitView:explicit});await h.scope.messagesBusy;await tick()
}
test('旧版空200不重试，跨标签已看广播兼容缺失活动水位',async()=>{
  const h=viewedRegressionHarness({response:async()=>({ok:true,status:200,text:async()=>''})});
  await openViewed(h);
  for(let i=0;i<3;i++){h.scope.flushPendingViewedSync();await tick()}
  assert.equal(h.viewedPosts.length,1);
  assert.equal(h.scope.tasks[0].unread_viewed,true);
  let channel;
  const peer=viewedRegressionHarness();
  peer.scope.BroadcastChannel=class{constructor(){channel=this}unref(){}};
  peer.scope.syncScopedSessionReads();
  channel.onmessage({data:{kind:'viewed',scope:'',id:SID_A,status:'completed',stamp:'old'}});
  assert.equal(peer.scope.tasks[0].unread_viewed,false);
  channel.onmessage({data:{kind:'viewed',scope:'',id:SID_A,status:'completed',stamp:'s1'}});
  assert.equal(peer.scope.tasks[0].unread_viewed,true);
  assert.equal(peer.scope.tasks[0].unread,true)
});
for(const mobile of [false,true])test(`滞后运行快照点进后最新正文与列表到齐才确认：mobile=${mobile}`,async()=>{
  const h=viewedRegressionHarness({mobile,initial:{status:'running',unread:false,content_stamp:'r1'}});
  await openViewed(h);assert.equal(h.viewedPosts.length,0);
  h.setServer({status:'completed',unread:true,content_stamp:'s1',last_activity_at:20});h.setReply('s1');
  await h.scope.refreshOnce();await tick();
  assert.equal(h.viewedPosts.length,1);assert.equal(h.scope.tasks[0].unread_viewed,true);
  assert.equal(h.scope.tasks[0].unread,true);assert.equal(h.readPosts.length,0)
});
test('点进旧轮已看快照后新轮到齐仍兑现本次明确查看意图',async()=>{
  const h=viewedRegressionHarness({initial:{unread_viewed:true}});await openViewed(h);
  h.setServer({content_stamp:'s2',last_activity_at:20,unread_viewed:false});h.setReply('s2');
  await h.scope.refreshOnce();await tick();assert.equal(h.viewedPosts.length,1);assert.equal(h.scope.tasks[0].unread_viewed,true)
});
test('手机后台完成不误消，前台恢复确认，列表残留selected不误消',async()=>{
  const h=viewedRegressionHarness({mobile:true,initial:{status:'running',unread:false,content_stamp:'r1'}});await openViewed(h);
  h.scope.document.visibilityState='hidden';h.setServer({status:'completed',unread:true,content_stamp:'s1'});h.setReply('s1');
  await h.scope.refreshOnce();await tick();assert.equal(h.viewedPosts.length,0);
  h.scope.document.visibilityState='visible';h.docListeners.visibilitychange();await tick();assert.equal(h.viewedPosts.length,1);
  h.getEl('shell').classList.remove('mobile-detail');h.setServer({content_stamp:'s2',last_activity_at:20,unread_viewed:false});h.setReply('s2');
  await h.scope.refreshOnce();await tick();h.docListeners.visibilitychange();
  assert.equal(h.viewedPosts.length,1);assert.equal(h.scope.tasks[0].unread_viewed,false)
});
for(const failure of ['503','offline'])test(`已看轮次${failure}失败退回列表后刷新补偿`,async()=>{
  let calls=0;
  const h=viewedRegressionHarness({mobile:true,response:async({server,setServer})=>{
    if(++calls===1){if(failure==='offline')throw Error('offline');return {ok:false,status:503}}
    setServer({...server,unread_viewed:true});return {ok:true,json:async()=>({unread_viewed:true})}
  }});
  await openViewed(h);assert.equal(calls,1);h.scope.select(null);
  await h.scope.refreshOnce();await tick();assert.equal(calls,2);assert.equal(h.server().unread_viewed,true);assert.equal(h.readPosts.length,0)
});
test('补偿前新轮到达作废队列，相同正文戳但水位前进也亮蓝点',async()=>{
  for(const stamp of ['s2','s1']){
    let calls=0;const h=viewedRegressionHarness({mobile:true,response:async()=>{calls++;return {ok:false,status:503}}});
    await openViewed(h);h.scope.select(null);h.setServer({content_stamp:stamp,last_activity_at:20,unread_viewed:false});
    await h.scope.refreshOnce();await tick();assert.equal(calls,1);assert.equal(h.scope.tasks[0].unread_viewed,false)
  }
});
test('服务端200 stale不假成功，撤销乐观态并拉新正文重新对账',async()=>{
  let calls=0,release;
  const h=viewedRegressionHarness({response:async({server,setServer})=>{
    if(++calls===1){setServer({...server,content_stamp:'s2',last_activity_at:20});h.setReply('s2');return {ok:true,json:async()=>({stale:true,unread_viewed:false})}}
    return new Promise(resolve=>{release=()=>{setServer({...server,unread_viewed:true});resolve({ok:true,json:async()=>({unread_viewed:true})})}})
  }});
  let revoked=false;h.scope.renderList=()=>{if(calls===1&&h.scope.tasks[0].unread_viewed===false)revoked=true};
  await openViewed(h);await h.scope.refreshBusy;await tick();
  assert.equal(revoked,true);assert.equal(calls,2);assert.equal(h.scope.shownStamp,'s2');release();await tick();
  assert.equal(h.scope.tasks[0].unread_viewed,true);assert.equal(h.readPosts.length,0)
});
test('桌面被动选中及已结算旧轮后静默新轮，须正文主动交互',async()=>{
  for(const explicit of [false,true]){
    const h=viewedRegressionHarness();await openViewed(h,explicit);assert.equal(h.viewedPosts.length,explicit?1:0);
    if(!explicit){h.getEl('conversation').dispatch('pointerdown');await tick();assert.equal(h.viewedPosts.length,1)}
    await h.scope.refreshOnce();h.setServer({content_stamp:'s2',last_activity_at:20,unread_viewed:false});h.setReply('s2');
    await h.scope.refreshOnce();await tick();assert.equal(h.viewedPosts.length,1);assert.equal(h.scope.tasks[0].unread_viewed,false);
    h.getEl('conversation').dispatch('wheel');await tick();assert.equal(h.viewedPosts.length,2);assert.equal(h.scope.tasks[0].unread_viewed,true)
  }
});
test('桌面明确打开稳定已看会话，权威列表结算后新轮不误消',async()=>{
  const h=viewedRegressionHarness({initial:{unread_viewed:true}});await openViewed(h);await h.scope.refreshOnce();
  h.setServer({content_stamp:'s2',last_activity_at:20,unread_viewed:false});h.setReply('s2');await h.scope.refreshOnce();await tick();
  assert.equal(h.viewedPosts.length,0);assert.equal(h.scope.tasks[0].unread_viewed,false);
  h.getEl('prompt').dispatch('focus');await tick();assert.equal(h.viewedPosts.length,1)
});
test('正文未就绪、加载失败与隐藏页面均不确认查看',async()=>{
  const h=viewedRegressionHarness();h.scope.selected=SID_A;h.scope.setSelectedViewIntent(SID_A,{explicit:true});
  h.scope.syncSelectedViewedState();assert.equal(h.viewedPosts.length,0);
  h.scope.shownRevision=1;h.scope.shownStamp='old';h.scope.syncSelectedViewedState();assert.equal(h.viewedPosts.length,0);
  h.scope.shownStamp='s1';h.scope.syncFailed=true;h.scope.syncSelectedViewedState();assert.equal(h.viewedPosts.length,0);
  h.scope.syncFailed=false;h.scope.document.visibilityState='hidden';h.scope.syncSelectedViewedState();assert.equal(h.viewedPosts.length,0)
});
test('非stale的200未写入回执撤销乐观态，后续刷新再次确认',async()=>{
  let calls=0;const h=viewedRegressionHarness({response:async()=>({ok:true,json:async()=>({unread_viewed:++calls>1})})});
  await openViewed(h);assert.equal(h.scope.tasks[0].unread_viewed,false);await h.scope.refreshOnce();await tick();
  assert.equal(calls,2);assert.equal(h.scope.tasks[0].unread_viewed,true)
});
test('连续stale最多追加两次拉取避免无限重入',async()=>{
  let calls=0;const h=viewedRegressionHarness({response:async()=>{calls++;return {ok:true,json:async()=>({stale:true,unread_viewed:false})}}});
  await openViewed(h);for(let i=0;i<5;i++){await h.scope.refreshBusy;await tick()}
  assert.equal(calls,3);assert.equal(h.scope.tasks[0].unread_viewed,false)
});
test('移动详情无查看意图时stale仍有界重对账',async()=>{
  let calls=0;const h=viewedRegressionHarness({mobile:true,response:async()=>{
    calls++;return {ok:true,status:200,text:async()=>JSON.stringify({stale:true,unread_viewed:false})}
  }});
  h.scope.selected=SID_A;h.getEl('shell').classList.add('mobile-detail');
  h.scope.shownRevision=1;h.scope.shownStamp='s1';h.scope.clearSelectedViewIntent();
  h.scope.syncSelectedViewedState();
  for(let i=0;i<8;i++){await h.scope.refreshBusy;await tick()}
  assert.equal(calls,3);assert.equal(h.scope.tasks[0].unread_viewed,false)
});
test('旧轮在途查看请求不阻塞新正文确认',async()=>{
  const releases=[];const h=viewedRegressionHarness({mobile:true,response:()=>new Promise(resolve=>releases.push(resolve))});
  await openViewed(h);assert.equal(releases.length,1);
  h.setServer({content_stamp:'s2',last_activity_at:20,unread_viewed:false});h.setReply('s2');
  await h.scope.refreshOnce();await tick();
  assert.equal(releases.length,2);
  releases[0]({ok:true,json:async()=>({stale:true,unread_viewed:false})});await tick();
  releases[1]({ok:true,json:async()=>({unread_viewed:true})});await tick();
  assert.equal(h.scope.tasks[0].unread_viewed,true);assert.equal(h.readPosts.length,0)
});
test('短暂回退快照不覆盖已看水位，随后前进立即失效',async()=>{
  const h=viewedRegressionHarness();await openViewed(h);const old={...h.server(),last_activity_at:9,unread_viewed:false};
  assert.equal(h.scope.applyMarkedViewedStamps([old])[0].unread_viewed,true);
  assert.equal(h.scope.applyMarkedViewedStamps([{...old,last_activity_at:11}])[0].unread_viewed,false)
});
test('无正文戳需完成初始同步，查看请求兼容空对象',async()=>{
  const h=viewedRegressionHarness({initial:{content_stamp:null}});h.scope.messagesLoading=true;h.scope.sessionInitialSyncPending=true;
  h.scope.selected=SID_A;h.scope.shownRevision=1;h.scope.setSelectedViewIntent(SID_A,{explicit:true});
  h.scope.syncSelectedViewedState();assert.equal(h.viewedPosts.length,0);h.scope.finishCachedMessageSync();await tick();
  assert.equal(h.viewedPosts[0].body,'{}');assert.equal(h.scope.tasks[0].unread,true)
});

test('后台补偿跨会话不串水位，切回前台重试仍只覆盖已看轮次',async()=>{
  let calls=0;
  const h=viewedRegressionHarness({mobile:true,response:async()=>({ok:++calls>1,status:calls===1?503:200,json:async()=>({unread_viewed:true})})});
  await openViewed(h);assert.equal(calls,1);
  h.scope.select(null);h.scope.document.visibilityState='hidden';
  h.scope.document.visibilityState='visible';h.docListeners.visibilitychange();await tick();
  assert.equal(calls,2);assert.equal(h.scope.selected,null);assert.equal(h.scope.tasks[0].unread,true);
  assert.equal(h.readPosts.length,0)
});

test('手动已读失败恢复的已看标记不能覆盖前进后的活动水位',async()=>{
  const h=viewedRegressionHarness();await openViewed(h);
  let fail;
  h.scope.fetch=async()=>new Promise((_resolve,reject)=>{fail=()=>reject(Error('offline'))});
  const request=h.scope.markRead(SID_A,{quiet:true});
  h.scope.tasks=[{...h.scope.tasks[0],last_activity_at:20,unread:true,unread_viewed:false}];
  fail();await request;
  const fresh={...h.scope.tasks[0],unread:true,unread_viewed:false};
  assert.equal(h.scope.applyMarkedViewedStamps([fresh])[0].unread_viewed,false)
});

test('暂缓未读不提前进入刚完成，释放后同步进入刚完成',()=>{
  const ctx=recentFinishedHarness();
  ctx.tasks=[{session_id:SID_A,status:'running',content_stamp:'running',unread:false}];
  ctx.syncRunningRecentFinished();
  Object.assign(ctx.tasks[0],{status:'completed',content_stamp:'done',_unreadPrefetchHeld:true});
  ctx.syncRunningRecentFinished();
  assert.equal(ctx.seen.has(SID_A),true);assert.equal(ctx.recent.has(SID_A),false);
  delete ctx.tasks[0]._unreadPrefetchHeld;ctx.tasks[0].unread=true;ctx.syncRunningRecentFinished();
  assert.equal(ctx.recent.has(SID_A),true);
});

test('侧栏与自动合回提示将交付门禁受阻与人工确认分开',()=>{
  const ctx=vm.createContext({document:{createElement:()=>makeEl()}});
  vm.runInContext(legacy('task-row.js','worktree.js'),ctx);
  for(const kind of ['deterministic_gate_pause','orchestration_review_required']){
    const task={team:{status:'paused_checkpoint',checkpoint:{kind,reason:'审查覆盖不足'}}};
    assert.equal(ctx.taskStatusLabel(task),'交付门禁受阻');
    assert.equal(ctx.taskStatusLabel({...task,needs_approval:true}),'交付门禁受阻');
    const banner=ctx.worktreeBlockedIntegration({task},{},'main','turn_paused','','',null,node=>node,()=>makeEl());
    const text=banner.children[0].textContent;
    assert.match(text,/交付门禁受阻：审查覆盖不足/);assert.doesNotMatch(text,/等待下方确认放行/);
  }
});


test('冷加载历史暂缓与释放不伪造运行记录或刚完成',()=>{
  const ctx=recentFinishedHarness();
  ctx.tasks=[{session_id:SID_A,status:'completed',unread:false,_unreadPrefetchHeld:true}];
  ctx.syncRunningRecentFinished();
  assert.equal(ctx.seen.has(SID_A),false);assert.equal(ctx.recent.has(SID_A),false);
  delete ctx.tasks[0]._unreadPrefetchHeld;ctx.tasks[0].unread=true;ctx.syncRunningRecentFinished();
  assert.equal(ctx.seen.has(SID_A),false);assert.equal(ctx.recent.has(SID_A),false);
});

test('列表签名包含交付门禁卡点类型以触发行重绘',()=>{
  assert.match(legacy('task-list.js'),/x\.team\.checkpoint\?\.kind\|\|''/);
});
