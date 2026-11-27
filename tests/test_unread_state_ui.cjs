const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {test} = require('node:test');

const html = fs.readFileSync(process.env.DASHBOARD_HTML || 'assets/dashboard.html', 'utf8');

function section(start, end) {
  const a = html.indexOf(start);
  const b = html.indexOf(end, a);
  assert.ok(a >= 0 && b > a, `Missing slice: ${start} -> ${end}`);
  return html.slice(a, b);
}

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
  return {
    id,
    hidden: false,
    checked: false,
    value: '',
    textContent: '',
    title: '',
    className: '',
    scrollTop: 0,
    dataset: {},
    classList: makeClassList(classes),
    replaceChildren() {},
    setAttribute() {},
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
  const messageGets = [];
  const renderListCalls = [];

  const scope = {
    AbortController, setTimeout, clearTimeout, Date, Math, Number, String, Array, JSON, Map, Set, Object, Promise, Error,
    URLSearchParams, encodeURIComponent,
    URL: {revokeObjectURL() {}},
    boardBase: '',
    boardPath: p => p,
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
      const t = scope.tasks.find(x => x.session_id === scope.selected);
      return t?.provider || 'codex';
    },
    renderList() {
      renderListCalls.push(scope.tasks.map(t => ({id: t.session_id, unread: !!t.unread})));
    },
    renderConversation() { scope.conversationRenders++; },
    conversationRenders: 0,
    showTask() {},
    renderQuestions() {},
    refreshFollowup: async () => {},
    refreshQuestions: async () => {},
    refreshConfirmation: async () => {},
    // State variables mirrored on scope so tests can inspect/mutate cleanly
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
    draft: null,
    backPending: false,
    backFallbackTimer: 0,
    fetch: async (url, options = {}) => {
      const method = (options.method || 'GET').toUpperCase();
      if (method === 'POST' && /\/api\/sessions\/[^/]+\/read$/.test(url)) {
        readPosts.push(url);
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

  const code = [
    section('  async function fetchBoardJson(', '  const $=id=>'),
    section('  function createMessageCache(', '  function idbConversationStore('),
    section('  function pathSelection(', '  function empty('),
    section('  function applyCachedConversation(', '  function formatFileUri('),
    section('  async function markRead(', '  function renderQuestions('),
    section('  function refresh(){', '  async function sendFollowup('),
    section('  async function readJson(', '  function newDraftId('),
    section('  function initNavigation(', '  function navigateToDraft('),
  ].join('\n');

  vm.createContext(scope);
  vm.runInContext(code, scope);
  scope.messageCache = scope.createMessageCache(null, 30);

  return {scope, getEl, docListeners, winListeners, readPosts, messageGets, renderListCalls};
}

const SID_A = '11111111-1111-4111-8111-111111111111';
const SID_B = '22222222-2222-4222-8222-222222222222';
const tick = () => new Promise(r => setTimeout(r, 0));

test('dashboard.html top-level state declares readingIds as a Set', () => {
  const decl = section('  let tasks=', '  const finalOnlyKey=');
  const ctx = {Map, Set};
  vm.createContext(ctx);
  vm.runInContext(decl + '\nthis.__readingIds = typeof readingIds !== "undefined" ? readingIds : null;', ctx);
  assert.ok(ctx.__readingIds instanceof Set, 'top-level state must declare readingIds = new Set()');
});

test('Bug 1: clicking a prefetched unread session marks it read even when loadMessages hits unchanged-revision early return', async () => {
  const sampleMsgs = [
    {role: 'user', text: 'hello'},
    {role: 'assistant', text: 'done', phase: 'final_answer'},
  ];
  const h = createBoardHarness({
    initialTasks: [{
      session_id: SID_A,
      provider: 'codex',
      status: 'completed',
      unread: true,
      content_stamp: '100:completed',
    }],
    fetchHandler: async (url, options = {}) => {
      if (url.includes(`/api/sessions/${SID_A}/messages`)) {
        const body = url.includes('since=2')
          ? {start: 0, messages: sampleMsgs, revision: 5, stamp: '100:completed'}
          : {messages: sampleMsgs, revision: 5, stamp: '100:completed'};
        return {ok: true, status: 200, text: async () => JSON.stringify(body)};
      }
      if (options.method === 'POST' && url === `/api/sessions/${SID_A}/read`) {
        return {ok: true, status: 200, text: async () => '{"ok":true}'};
      }
      throw new Error(`Unexpected fetch: ${url}`);
    },
  });

  // 1. Background prefetch caches the unread session's latest revision and stamp.
  await h.scope.prefetchConversations();
  const cached = h.scope.messageCache.peek(SID_A);
  assert.equal(cached?.revision, 5);
  assert.equal(cached?.stamp, '100:completed');
  assert.equal(h.readPosts.length, 0, 'prefetch must not mark the session read');

  // 2. User clicks the unread session in the sidebar.
  h.scope.navigateToTask(SID_A, true);
  // Wait for showCachedConversation -> refreshMessages -> loadMessages -> markRead.
  await tick();
  await h.scope.messagesBusy;
  await tick();

  assert.deepEqual(h.readPosts, [`/api/sessions/${SID_A}/read`], 'clicking a prefetched unread session must POST /read');
  assert.equal(h.scope.tasks[0].unread, false, 'unread flag must clear in list state');
  assert.equal(h.scope.pendingRead, false);
});

test('Bug 2a: visible open session completing a turn marks itself read automatically', async () => {
  const turnMsgs = [
    {role: 'user', text: 'run task'},
    {role: 'assistant', text: 'finished', phase: 'final_answer'},
  ];
  const h = createBoardHarness({
    initialTasks: [{
      session_id: SID_A,
      provider: 'antigravity',
      status: 'running',
      unread: false,
      content_stamp: '50:running',
    }],
    fetchHandler: async (url, options = {}) => {
      if (url === '/api/sessions') {
        const body = {
          sessions: [{
            session_id: SID_A,
            provider: 'antigravity',
            status: 'completed',
            unread: true,
            content_stamp: '100:completed',
          }],
        };
        return {ok: true, status: 200, text: async () => JSON.stringify(body)};
      }
      if (url.includes(`/api/sessions/${SID_A}/messages`)) {
        const body = {messages: turnMsgs, revision: 5, stamp: '100:completed'};
        return {ok: true, status: 200, text: async () => JSON.stringify(body)};
      }
      if (options.method === 'POST' && url === `/api/sessions/${SID_A}/read`) {
        return {ok: true, status: 200, text: async () => '{"ok":true}'};
      }
      throw new Error(`Unexpected fetch: ${url}`);
    },
  });

  // Session is already open and visible while running (pendingRead is false).
  h.scope.selected = SID_A;
  h.scope.shownRevision = 2;
  h.scope.shownStamp = '50:running';
  h.scope.serverMessages = [{role: 'user', text: 'run task'}];
  h.scope.pendingRead = false;

  await h.scope.refreshOnce();
  await tick();

  assert.deepEqual(h.readPosts, [`/api/sessions/${SID_A}/read`], 'visible open session completing a turn must POST /read');
  assert.equal(h.scope.tasks[0].unread, false);
});

test('Bug 2b: hidden tab does not mark completed session read until tab returns via resume()', async () => {
  const turnMsgs = [
    {role: 'user', text: 'q'},
    {role: 'assistant', text: 'a', phase: 'final_answer'},
  ];
  const h = createBoardHarness({
    visibilityState: 'hidden',
    initialTasks: [{
      session_id: SID_A,
      provider: 'claude',
      status: 'running',
      unread: false,
      content_stamp: '50:running',
    }],
    fetchHandler: async (url, options = {}) => {
      if (url === '/api/sessions') {
        return {
          ok: true,
          status: 200,
          text: async () => JSON.stringify({
            sessions: [{
              session_id: SID_A,
              provider: 'claude',
              status: 'completed',
              unread: true,
              content_stamp: '100:completed',
            }],
          }),
        };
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
  h.scope.serverMessages = [{role: 'user', text: 'q'}];

  // Turn completes while browser tab is hidden.
  await h.scope.refreshOnce();
  await tick();
  assert.deepEqual(h.readPosts, [], 'hidden tab must NOT mark completed session read');
  assert.equal(h.scope.tasks[0].unread, true);

  // User returns to the tab -> resume() runs.
  h.scope.document.visibilityState = 'visible';
  h.scope.resume();
  clearTimeout(h.scope.kickTimer);
  await tick();

  assert.deepEqual(h.readPosts, [`/api/sessions/${SID_A}/read`], 'returning to visible tab must mark open completed session read');
  assert.equal(h.scope.tasks[0].unread, false);
});

test('Bug 2c: mobile layout on list view does not mark read until mobile-detail is active', async () => {
  const h = createBoardHarness({
    mobile: true,
    mobileDetail: false,
    initialTasks: [{
      session_id: SID_A,
      provider: 'codex',
      status: 'completed',
      unread: true,
      content_stamp: '100:completed',
    }],
    fetchHandler: async (url, options = {}) => {
      if (options.method === 'POST' && url === `/api/sessions/${SID_A}/read`) {
        return {ok: true, status: 200, text: async () => '{"ok":true}'};
      }
      throw new Error(`Unexpected fetch: ${url}`);
    },
  });

  h.scope.selected = SID_A;
  h.scope.shownRevision = 5;
  h.scope.shownStamp = '100:completed';

  assert.equal(typeof h.scope.isDetailVisibleForRead, 'function', 'isDetailVisibleForRead helper must exist');
  assert.equal(h.scope.isDetailVisibleForRead(), false);
  h.scope.maybeMarkSelectedRead(true);
  await tick();
  assert.deepEqual(h.readPosts, [], 'mobile list view must not mark read');

  h.getEl('shell').classList.add('mobile-detail');
  assert.equal(h.scope.isDetailVisibleForRead(), true);
  h.scope.maybeMarkSelectedRead(false);
  await tick();
  assert.deepEqual(h.readPosts, [`/api/sessions/${SID_A}/read`]);
  assert.equal(h.scope.tasks[0].unread, false);
});

test('Bug 2d: /?task=<id> race where /messages resolves before /api/sessions still marks read once tasks arrive', async () => {
  const msgs = [{role: 'user', text: 'hi'}, {role: 'assistant', text: 'ok', phase: 'final_answer'}];
  const h = createBoardHarness({
    initialTasks: [],
    pathname: '/',
    search: `?task=${SID_A}`,
    fetchHandler: async (url, options = {}) => {
      if (url.includes(`/api/sessions/${SID_A}/messages`)) {
        return {ok: true, status: 200, text: async () => JSON.stringify({messages: msgs, revision: 5, stamp: '100:completed'})};
      }
      if (url === '/api/sessions') {
        return {
          ok: true,
          status: 200,
          text: async () => JSON.stringify({
            sessions: [{
              session_id: SID_A,
              provider: 'codex',
              status: 'completed',
              unread: true,
              content_stamp: '100:completed',
            }],
          }),
        };
      }
      if (options.method === 'POST' && url === `/api/sessions/${SID_A}/read`) {
        return {ok: true, status: 200, text: async () => '{"ok":true}'};
      }
      throw new Error(`Unexpected fetch: ${url}`);
    },
  });

  // initNavigation selects SID_A with pendingRead=true before /api/sessions returns.
  h.scope.initNavigation();
  await tick();
  await h.scope.messagesBusy;
  await tick();
  assert.equal(h.scope.shownRevision, 5);
  assert.equal(h.scope.shownStamp, '100:completed');
  assert.equal(h.scope.pendingRead, true, 'pendingRead must stay true while tasks list is still empty');
  assert.deepEqual(h.readPosts, []);

  // Now /api/sessions returns with matching content_stamp (so behind === false).
  await h.scope.refreshOnce();
  await tick();
  assert.deepEqual(h.readPosts, [`/api/sessions/${SID_A}/read`], 'refreshOnce must complete deferred pendingRead');
  assert.equal(h.scope.pendingRead, false);
  assert.equal(h.scope.tasks[0].unread, false);
});

test('Bug 2e: desktop initial load auto-selects first unread session and marks it read', async () => {
  const msgs = [{role: 'user', text: 'hi'}, {role: 'assistant', text: 'reply', phase: 'final_answer'}];
  const h = createBoardHarness({
    mobile: false,
    initialTasks: [],
    fetchHandler: async (url, options = {}) => {
      if (url === '/api/sessions') {
        return {
          ok: true,
          status: 200,
          text: async () => JSON.stringify({
            sessions: [{
              session_id: SID_A,
              provider: 'codex',
              status: 'completed',
              unread: true,
              content_stamp: '100:completed',
            }],
          }),
        };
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
  assert.deepEqual(h.readPosts, [`/api/sessions/${SID_A}/read`], 'desktop auto-selected unread session must be marked read');
  assert.equal(h.scope.tasks[0].unread, false);
});

test('Bug 2f: markRead is optimistic, deduplicates in-flight calls, prevents refreshOnce flicker, and restores unread on failure', async () => {
  let resolveReadA;
  const h = createBoardHarness({
    initialTasks: [
      {session_id: SID_A, provider: 'codex', status: 'completed', unread: true, content_stamp: '100:completed'},
      {session_id: SID_B, provider: 'claude', status: 'completed', unread: true, content_stamp: '200:completed'},
    ],
    fetchHandler: async (url, options = {}) => {
      if (options.method === 'POST' && url === `/api/sessions/${SID_A}/read`) {
        return await new Promise(resolve => { resolveReadA = resolve; });
      }
      if (options.method === 'POST' && url === `/api/sessions/${SID_B}/read`) {
        return {ok: false, status: 500, text: async () => '{"error":"boom"}'};
      }
      if (url === '/api/sessions') {
        // Stale snapshot still reporting SID_A unread while POST /read is in flight.
        return {
          ok: true,
          status: 200,
          text: async () => JSON.stringify({
            sessions: [
              {session_id: SID_A, provider: 'codex', status: 'completed', unread: true, content_stamp: '100:completed'},
              {session_id: SID_B, provider: 'claude', status: 'completed', unread: true, content_stamp: '200:completed'},
            ],
          }),
        };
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

  // 1. Optimistic clear before POST completes + deduplication.
  const p1 = h.scope.markRead(SID_A);
  assert.equal(h.scope.tasks[0].unread, false, 'markRead must clear unread optimistically before POST settles');
  assert.ok(h.renderListCalls.length >= 1, 'optimistic clear must re-render the list immediately');

  const p2 = h.scope.markRead(SID_A);
  assert.equal(h.readPosts.length, 1, 'duplicate markRead while in flight must be ignored');

  // 2. Stale /api/sessions poll while POST /read is in flight must not flicker unread back to true.
  await h.scope.refreshOnce();
  assert.equal(h.scope.tasks[0].unread, false, 'refreshOnce must not flicker unread=true while POST /read is in flight');

  resolveReadA({ok: true, status: 200, text: async () => '{"ok":true}'});
  await Promise.all([p1, p2]);
  assert.equal(h.scope.tasks[0].unread, false);
  assert.equal(h.scope.readingIds.has(SID_A), false);

  // 3. Failed POST /read restores unread=true and re-renders list.
  const rendersBeforeFail = h.renderListCalls.length;
  await h.scope.markRead(SID_B);
  assert.equal(h.scope.tasks[1].unread, true, 'failed POST /read must restore unread=true');
  assert.ok(h.renderListCalls.length >= rendersBeforeFail + 2, 'optimistic clear + failure rollback both render list');
});
