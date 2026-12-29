'use strict';

const assert = require('node:assert/strict');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy} = require('./harness/frontend.cjs');

const SID_A = '11111111-1111-4111-8111-111111111111';
const SID_B = '22222222-2222-4222-8222-222222222222';
const SID_C = '33333333-3333-4333-8333-333333333333';
const SID_D = '44444444-4444-4444-8444-444444444444';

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
  return {
    id,
    tag: 'div',
    hidden: false,
    checked: false,
    disabled: false,
    value: '',
    textContent: '',
    title: '',
    className: '',
    scrollTop: 0,
    dataset: {},
    children: [],
    parentNode: null,
    classList: makeClassList(classes),
    get firstChild() { return this.children[0] || null; },
    get nextSibling() { return this.parentNode?.children[this.parentNode.children.indexOf(this) + 1] || null; },
    append(...nodes) { for (const node of nodes) this.insertBefore(node, null); },
    insertBefore(node, before) {
      node.remove?.();
      node.parentNode = this;
      this.children.splice(before ? this.children.indexOf(before) : this.children.length, 0, node);
    },
    remove() {
      if (!this.parentNode) return;
      this.parentNode.children.splice(this.parentNode.children.indexOf(this), 1);
      this.parentNode = null;
    },
    replaceChildren(...nodes) {
      for (const child of [...this.children]) child.remove?.();
      this.children = [];
      this.append(...nodes);
    },
    addEventListener(name, handler) { listeners.set(name, handler); },
    dispatchEvent(event) { return listeners.get(event.type)?.(event); },
    setAttribute() {},
    focus() {},
    querySelector() { return null; },
  };
}

function createFullBoardFixture({
  initialTasks = [],
  mobile = true,
  store = null,
  fetchHandler,
  EventSourceCtor = null,
} = {}) {
  const els = new Map();
  const getEl = (id) => {
    if (!els.has(id)) els.set(id, makeEl(id));
    return els.get(id);
  };
  const docListeners = {};
  const winListeners = {};
  const requests = [];
  const renderSnapshots = [];

  const scope = {
    AbortController, setTimeout, clearTimeout, Date, Math, Number, String, Array, JSON, Map, Set, Object, Promise, Error,
    URLSearchParams, encodeURIComponent,
    crypto: {randomUUID: () => 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'},
    URL: {revokeObjectURL() {}},
    boardBase: '',
    boardPath: (p) => p,
    idPattern: /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/,
    $: getEl,
    list: getEl('list'),
    messages: getEl('messages'),
    location: {pathname: '/', search: ''},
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
      if (query === '(any-hover:hover)') return {matches: !mobile};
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
      visibilityState: 'visible',
      body: makeEl('body'),
      querySelectorAll: () => [],
      createElement: (tag) => Object.assign(makeEl(), {tag}),
      createTextNode: (text) => ({tag: '#text', textContent: text}),
      addEventListener(name, fn) { docListeners[name] = fn; },
    },
    addEventListener(name, fn) { winListeners[name] = fn; },
    conversationScroller: {reset() {}, beforeRender() {}, afterRender() {}, latest() {}},
    messageNodes: new Map(),
    promptDrafts: {load: () => '', save() {}},
    optimisticBySession: new Map(),
    clearPendingPhotos() { scope.pendingPhotos = []; },
    renderPendingPhotos() {},
    schedulePromptResize() {},
    empty: (text) => Object.assign(makeEl(), {textContent: text}),
    selectedProvider: () => scope.tasks.find((x) => x.session_id === scope.selected)?.provider || 'codex',
    renderList() {},
    showTask() { scope.showTaskCalls++; },
    showTaskCalls: 0,
    renderQuestions() {},
    renderDraftComposer() {},
    hostIcon: () => makeEl('span'),
    dateTime: {format: () => ''},
    antigravityUsesCli: () => false,
    awaitNewSession: async () => {},
    refreshQuestions: async () => {},
    refreshConfirmation: async () => {},
    newRequestId: () => 'req-new-1',
    selectionGeneration: 0,
    tasks: initialTasks,
    selected: null,
    shownRevision: -1,
    renderedCount: 0,
    lastWasProcess: false,
    lastSelectedRunning: null,
    listSignature: '',
    followup: null,
    queuedMessages: [],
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
    messagesLoading: false,
    sessionInitialSyncPending: false,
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
      requests.push({method, url, options, at: Date.now()});
      return await fetchHandler(url, options);
    },
  };
  if (EventSourceCtor) scope.EventSource = EventSourceCtor;

  vm.createContext(scope);
  vm.runInContext(legacy(
    'api.js',
    'message-cache.js',
    'hosts.js',
    'outbox.js',
    'conversation.js',
    'task-row.js',
    'sync.js',
    'live-updates.js',
    'live-updates-bindings.js',
    'followups.js',
    'confirmation.js',
    'refresh.js',
    'draft.js',
    'navigation.js',
  ), scope);
  scope.messageCache = scope.createMessageCache(store, 30);
  const renderConversation = scope.renderConversation;
  scope.renderConversation = () => {
    renderSnapshots.push({
      at: Date.now(),
      selected: scope.selected,
      serverCount: scope.serverMessages.length,
      optimistic: scope.selected ? scope.optimisticItems(scope.selected).map((x) => ({
        requestId: x.requestId, text: x.text, state: x.state,
      })) : [],
    });
  };
  return {scope, requests, renderSnapshots, renderConversation, docListeners, winListeners, getEl};
}

test('composer renders follow-ups and follows the bottom synchronously, despite stale team worker status', () => {
  for (const teamStatus of [null, 'idle', 'paused_checkpoint', 'failed', 'stopped', 'running']) {
    const shouldQueue = teamStatus === 'running';
    const task = {session_id: SID_A, provider: teamStatus ? 'team' : 'codex', status: teamStatus ? 'running' : 'completed'};
    if (teamStatus) task.team = {enabled: true, status: teamStatus};
    const h = createFullBoardFixture({initialTasks: [task]});
    const order = [];
    h.scope.selected = SID_A;
    h.scope.followup = teamStatus ? {status: 'running'} : null;
    h.scope.conversationScroller.latest = () => order.push('follow bottom');
    h.scope.renderQueuedPanel = () => {};
    h.scope.renderConversation = () => {
      order.push('render');
      h.renderConversation();
    };
    h.scope.sendFollowup = (item) => {
      assert.equal(item.willQueue, shouldQueue, teamStatus);
      if (!shouldQueue) {
        assert.equal(h.scope.messages.children[0].children[1].children[0].textContent, '立即显示这条追问');
      }
      order.push('send');
    };
    vm.runInContext(legacy('composer-bindings.js'), h.scope);
    h.getEl('prompt').value = '立即显示这条追问';
    h.getEl('form').dispatchEvent({type: 'submit', preventDefault() {}});
    assert.deepEqual(order, ['follow bottom', 'render', 'send']);
    assert.equal(h.getEl('prompt').value, '');
  }
});

test('an outbox queued receipt leaves immediate sends in the conversation and real queued sends in the queue panel', async () => {
  for (const queued of [false, true]) {
    const task = {session_id: SID_A, provider: 'codex', status: queued ? 'running' : 'completed'};
    const row = {requestId: 'req-new-1', state: 'queued', text: '测试延迟回执', baselineCount: 0, baselineMatches: 0};
    const queue = queued ? [{request_id: row.requestId, text: row.text}] : [];
    let finishPost;
    const post = new Promise(resolve => { finishPost = resolve; });
    let markPostStarted;
    const postStarted = new Promise(resolve => { markPostStarted = resolve; });
    let messagesPayload = {messages: [], revision: 1, queued_messages: queue, outbox: [row]};
    const json = data => ({ok: true, status: 202, text: async () => JSON.stringify(data)});
    const h = createFullBoardFixture({initialTasks: [task], fetchHandler: (url, options) => {
      if (url.endsWith('/followup') && options.method === 'POST') {
        markPostStarted();
        return post;
      }
      if (url.includes('/messages')) return json(messagesPayload);
      throw Error(`Unexpected request: ${url}`);
    }});
    const {scope, renderConversation, getEl, requests} = h;
    scope.selected = SID_A;
    scope.uiText = (_key, fallback) => fallback;
    scope.messageNode = message => Object.assign(makeEl(), {className: 'message user', textContent: message.text});
    scope.refresh = () => {};
    scope.refreshMessages = () => {};
    vm.runInContext(legacy('composer.js', 'composer-bindings.js'), scope);
    scope.renderComposer = current => scope.renderQueuedPanel(current);
    scope.renderConversation = renderConversation;

    let sending;
    const sendFollowup = scope.sendFollowup;
    scope.sendFollowup = item => { sending = sendFollowup(item); };
    getEl('prompt').value = row.text;
    getEl('form').dispatchEvent({type: 'submit', preventDefault() {}});
    const optimisticBubbles = () => scope.messages.children.filter(node => node.className?.includes('message user optimistic'));
    assert.equal(optimisticBubbles().length, queued ? 0 : 1, 'must render before the POST resolves');
    assert.equal(getEl('queued-panel').hidden, !queued);

    await postStarted;
    assert.equal(requests.length, 1);
    finishPost(json({queued, queued_messages: queue, outbox: [row]}));
    await sending;
    assert.equal(scope.optimisticItems(SID_A)[0].state, 'queued');
    assert.equal(scope.optimisticItems(SID_A)[0].willQueue, queued);
    assert.equal(optimisticBubbles().length, queued ? 0 : 1);
    assert.equal(getEl('queued-panel').hidden, !queued);
    if (queued) {
      assert.equal(getEl('queued-list').children.length, 1);
      delete scope.optimisticItems(SID_A)[0].willQueue;
      scope.renderConversation();
      assert.equal(optimisticBubbles().length, 0, 'server queue membership alone must hide the bubble');
      assert.equal(getEl('queued-list').children.length, 1);
    } else {
      assert.equal(optimisticBubbles()[0].children[0].children[1].textContent, '发送中…');
      messagesPayload = {...messagesPayload, outbox: []};
      await scope.loadMessages();
      assert.equal(optimisticBubbles().length, 1, 'an empty outbox before the transcript must retain the bubble');
    }

    messagesPayload = {messages: [{role: 'user', text: row.text, request_id: row.requestId}], revision: 2, queued_messages: [], outbox: [row]};
    await scope.loadMessages();
    assert.equal(scope.messages.children.length, 1);
    assert.equal(scope.messages.firstChild.textContent, row.text);
    assert.equal(optimisticBubbles().length, 0);
    assert.equal(getEl('queued-panel').hidden, true);
    assert.equal(scope.reconcileOutbox(SID_A, [row]), false, 'stale queued outbox cannot resurrect a landed bubble');
  }
});

test('accepted outbox messages remain until the transcript arrives and stale outbox rows do not duplicate them', async () => {
  const rows = ['sent', 'delivered'].map(state => ({
    requestId: `req-${state}`, text: `消息 ${state}`, state, baselineCount: 0, baselineMatches: 0,
  }));
  let transcript = [];
  const h = createFullBoardFixture({
    initialTasks: [{session_id: SID_A, provider: 'codex', status: 'running'}],
    fetchHandler: async () => ({ok: true, text: async () => JSON.stringify({messages: transcript, revision: transcript.length, outbox: []})}),
  });
  h.scope.selected = SID_A;
  h.scope.reconcileOutbox(SID_A, rows);
  await h.scope.loadMessages();
  assert.equal(h.renderSnapshots.at(-1).serverCount, 0);
  assert.equal(h.renderSnapshots.at(-1).optimistic.length, rows.length);

  transcript = rows.map(row => ({role: 'user', text: row.text, request_id: row.requestId}));
  await h.scope.loadMessages();
  assert.equal(h.renderSnapshots.at(-1).serverCount, rows.length);
  assert.equal(h.renderSnapshots.at(-1).optimistic.length, 0);
  assert.equal(h.scope.reconcileOutbox(SID_A, rows), false);
  assert.equal(h.scope.optimisticItems(SID_A).length, 0);
});

for (const [name, terminalMessage] of [
  ['assistant final answer', {role: 'assistant', phase: 'final_answer', timestamp: 1_797_167_579}],
  ['newer user message', {role: 'user', text: '新提问', timestamp: 1_797_167_579_000}],
]) {
  test(`an empty server outbox drops a delivered internal bubble on the same refresh as a ${name}`, async () => {
    const sentAt = 1_797_165_494;
    const row = {requestId: 'team_req_internal', text: 'Tower 发布终态回执已送达', state: 'delivered',
      createdAt: name === 'newer user message' ? sentAt * 1000 : sentAt};
    let transcript = [];
    const h = createFullBoardFixture({
      initialTasks: [{session_id: SID_A, provider: 'codex', status: 'running'}],
      fetchHandler: async () => ({ok: true, text: async () => JSON.stringify({
        messages: transcript, revision: transcript.length + 1, outbox: [],
      })}),
    });
    const {scope} = h;
    scope.selected = SID_A;
    scope.reconcileOutbox(SID_A, [row]);
    const revoked = [];
    scope.URL = {revokeObjectURL: url => revoked.push(url)};
    scope.optimisticItems(SID_A)[0].photos = [{url: 'blob:pending-photo'}];

    await scope.loadMessages();
    assert.equal(h.renderSnapshots.at(-1).optimistic.length, 1);
    transcript = [
      {role: 'user', text: '早先提问', timestamp: sentAt - 60},
      {role: 'assistant', phase: 'final_answer', timestamp: sentAt + 1},
      {role: 'assistant', phase: 'commentary', timestamp: sentAt + 15},
      {role: 'assistant', kind: 'tool_call', timestamp: sentAt + 20},
      {role: 'assistant', phase: 'final_answer', is_intermediate: true, timestamp: sentAt + 25},
      {role: 'assistant', phase: 'final_answer', team_meta: {is_intermediate: true}, timestamp: sentAt + 30},
    ];
    await scope.loadMessages();
    assert.equal(h.renderSnapshots.at(-1).optimistic.length, 1);
    assert.deepEqual(revoked, []);

    transcript = [...transcript, terminalMessage];
    await scope.loadMessages();
    assert.equal(h.renderSnapshots.at(-1).serverCount, transcript.length);
    assert.equal(h.renderSnapshots.at(-1).optimistic.length, 0);
    assert.deepEqual(revoked, ['blob:pending-photo']);
  });
}

test('a matching completed followup supersedes an accepted server bubble only after its baseline advances', () => {
  const {scope} = createFullBoardFixture();
  const requestId = 'team_req_completed';
  scope.selected = SID_A;
  scope.reconcileOutbox(SID_A, [{requestId, state: 'delivered', baselineCount: 1}]);
  scope.followup = {status: 'completed', client_request_id: requestId};
  scope.serverMessages = [{role: 'assistant', phase: 'commentary'}];
  assert.equal(scope.reconcileOutbox(SID_A, []), false);
  scope.serverMessages.push({role: 'assistant', phase: 'final_answer'});
  scope.followup.client_request_id = 'another-request';
  assert.equal(scope.reconcileOutbox(SID_A, []), false);
  scope.followup.client_request_id = requestId;
  assert.equal(scope.reconcileOutbox(SID_A, []), true);
  assert.equal(scope.optimisticItems(SID_A).length, 0);
});

test('draft lays out text and image immediately and hands both to the new thread before any message fetch resolves', async () => {
  let createResponse;
  const createPending = new Promise(resolve => { createResponse = resolve; });
  const waitingForSync = new Promise(() => {});
  const order = [];
  const h = createFullBoardFixture({
    fetchHandler: (url) => {
      if (url === '/api/drafts/draft-immediate/uploads') {
        order.push('upload');
        return {ok: true, text: async () => '{"image_id":"d-0.png"}'};
      }
      if (url === '/api/threads') return createPending;
      return waitingForSync;
    },
  });
  h.scope.conversationScroller.latest = () => order.push('follow bottom');
  h.scope.conversationScroller.afterRender = () => order.push('render');
  h.scope.draft = {host: 'codex', root: '/work/demo', name: 'demo', target: {folderPath: '/work/demo'}, id: 'draft-immediate'};
  const photo = {file: {name: '图.png'}, type: 'image/png', url: 'blob:draft-preview'};
  h.scope.pendingPhotos = [photo];
  h.getEl('prompt').value = '第一条图文消息';

  const send = h.scope.sendDraft();
  const bubble = h.scope.messages.children[0];
  assert.match(bubble.className, /message user optimistic/);
  assert.equal(bubble.children[0].children[1].textContent, '正在创建会话…');
  assert.equal(bubble.children[1].children[0].textContent, '第一条图文消息');
  assert.equal(bubble.children[1].children[1].children[0].children[0].src, photo.url);
  assert.equal(h.getEl('prompt').value, '');
  assert.deepEqual(order, ['follow bottom', 'render', 'upload']);

  createResponse({ok: true, text: async () => JSON.stringify({threadId: SID_A, pending: false})});
  await send;
  assert.equal(h.scope.selected, SID_A);
  const firstRender = h.renderSnapshots.find(snapshot => snapshot.selected === SID_A);
  assert.equal(firstRender.serverCount, 0);
  assert.equal(firstRender.optimistic[0].text, '第一条图文消息');
  assert.equal(firstRender.optimistic[0].state, 'sent');
  assert.equal(h.scope.optimisticItems(SID_A)[0].photos[0], photo);
});

test('sendFollowup uploads up to 4 photos concurrently preserving index order and consumes POST 202 outbox without GET /followup', async () => {
  let inFlight = 0;
  let peakInFlight = 0;
  const delays = [50, 10, 40, 5, 30, 15];
  let postedBody = null;
  let followupGetCount = 0;
  let refreshStarted = false;

  const h = createFullBoardFixture({
    initialTasks: [{session_id: SID_A, provider: 'antigravity', status: 'completed', content_stamp: '10:completed'}],
    fetchHandler: async (url, options = {}) => {
      if (url === `/api/sessions/${SID_A}/uploads`) {
        const idx = Number(options.body.index);
        inFlight++;
        peakInFlight = Math.max(peakInFlight, inFlight);
        await new Promise((r) => setTimeout(r, delays[idx]));
        inFlight--;
        return {ok: true, status: 201, text: async () => JSON.stringify({image_id: `img-${idx}.png`})};
      }
      if (url === `/api/sessions/${SID_A}/followup` && options.method === 'POST') {
        postedBody = JSON.parse(options.body);
        return {
          ok: true,
          status: 202,
          text: async () => JSON.stringify({
            ok: true,
            client_request_id: postedBody.client_request_id,
            queued: false,
            followup: {status: 'running', client_request_id: postedBody.client_request_id},
            outbox: [{
              requestId: postedBody.client_request_id,
              text: postedBody.prompt,
              imageIds: postedBody.image_ids,
              images: postedBody.image_ids.map((id, i) => ({url: `/api/sessions/${SID_A}/uploads/${id}`, alt: `图片 ${i + 1}`})),
              quote: null, model: '', effort: '',
              state: 'delivered', stopped: false, error: '',
              baselineCount: 0, baselineMatches: 0, createdAt: 1000, updatedAt: 1000,
            }],
          }),
        };
      }
      if (url === `/api/sessions/${SID_A}/followup` && (!options.method || options.method === 'GET')) {
        followupGetCount++;
        // Would block for 1s if sendFollowup mistakenly awaited refreshFollowup()
        await new Promise((r) => setTimeout(r, 1000));
        return {ok: true, status: 200, text: async () => JSON.stringify({followup: null, outbox: []})};
      }
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) {
        refreshStarted = true;
        // Slow refresh must NOT block sendFollowup clearing busy=false
        await new Promise((r) => setTimeout(r, 200));
        return {ok: true, status: 200, text: async () => JSON.stringify({sessions: h.scope.tasks})};
      }
      return {ok: true, status: 200, text: async () => '{}'};
    },
  });

  h.scope.selected = SID_A;
  const photos = delays.map((_, index) => ({file: {index, name: `p${index}.png`}, type: 'image/png', url: `blob:${index}`}));
  const item = {
    sessionId: SID_A,
    requestId: 'req-fast-send-1',
    text: '六张图并发上传',
    photos,
    imageIds: [],
    state: 'pending',
    error: '',
    baselineCount: 0,
    baselineMatches: 0,
  };
  h.scope.optimisticItems(SID_A).push(item);

  const t0 = Date.now();
  await h.scope.sendFollowup(item);
  const elapsed = Date.now() - t0;

  assert.equal(peakInFlight, 4, `expected bounded concurrency of 4, saw peak ${peakInFlight}`);
  assert.deepEqual(Array.from(postedBody.image_ids), ['img-0.png', 'img-1.png', 'img-2.png', 'img-3.png', 'img-4.png', 'img-5.png']);
  assert.equal(followupGetCount, 0, 'sendFollowup must consume POST 202 outbox without blocking GET /followup');
  assert.equal(h.scope.busy, false, 'busy must clear immediately after POST 202');
  assert.equal(item.state, 'delivered', 'item state must immediately reconcile from POST 202 outbox');
  assert.equal(refreshStarted, true, 'sendFollowup should trigger background refresh()');
  assert.ok(elapsed < 180, `sendFollowup must not block on slow refresh() or GET /followup (took ${elapsed}ms)`);
});

test('sendDraft uploads photos with bounded concurrency 4 preserving index order', async () => {
  let inFlight = 0;
  let peakInFlight = 0;
  const delays = [45, 10, 35, 5, 25];
  let createdBody = null;

  const h = createFullBoardFixture({
    fetchHandler: async (url, options = {}) => {
      if (url.includes('/api/drafts/') && url.endsWith('/uploads')) {
        const idx = Number(options.body.index);
        inFlight++;
        peakInFlight = Math.max(peakInFlight, inFlight);
        await new Promise((r) => setTimeout(r, delays[idx]));
        inFlight--;
        return {ok: true, status: 201, text: async () => JSON.stringify({image_id: `d-${idx}.png`})};
      }
      if (url === '/api/threads') {
        createdBody = JSON.parse(options.body);
        return {ok: true, status: 200, text: async () => JSON.stringify({threadId: SID_A, pending: false})};
      }
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) {
        return {ok: true, status: 200, text: async () => JSON.stringify({sessions: [{session_id: SID_A, provider: 'codex', status: 'running', content_stamp: '1:running'}]})};
      }
      return {ok: true, status: 200, text: async () => JSON.stringify({messages: [], revision: 0, stamp: '1:running'})};
    },
  });

  h.scope.draft = {host: 'codex', root: '/work/demo', name: 'demo', target: {folderPath: '/work/demo'}, id: 'draft-1', sending: false, error: '', trusted: true, trust: false, model: '', effort: ''};
  h.getEl('prompt').value = '新建带图任务';
  h.scope.pendingPhotos = delays.map((_, index) => ({file: {index, name: `d${index}.png`}, type: 'image/png', url: `blob:d${index}`}));

  await h.scope.sendDraft();
  assert.equal(peakInFlight, 4, `draft upload expected concurrency 4, saw ${peakInFlight}`);
  assert.deepEqual(Array.from(createdBody.image_ids), ['d-0.png', 'd-1.png', 'd-2.png', 'd-3.png', 'd-4.png']);
});

function boardReply(data) {
  return {ok: true, status: 200, text: async () => JSON.stringify(data)};
}

function messageRequests(h) {
  return h.requests.filter(({url}) => url.includes('/messages'));
}

function trackLoadingGrace(h) {
  const timers = new Map();
  const inserted = [];
  h.scope.setTimeout = (fn, delay, ...args) => {
    if (delay !== 100) return setTimeout(fn, delay, ...args);
    const id = Symbol('loading grace');
    timers.set(id, fn);
    return id;
  };
  h.scope.clearTimeout = id => {
    if (typeof id === 'symbol') timers.delete(id);
    else clearTimeout(id);
  };
  const messages = h.getEl('messages');
  const replace = messages.replaceChildren.bind(messages);
  messages.replaceChildren = (...nodes) => {
    inserted.push(...nodes.filter(node => node.className === 'conv-loading-shell'));
    replace(...nodes);
  };
  return {timers, inserted, expire() {
    for (const [id, fn] of timers) {
      timers.delete(id);
      fn();
    }
  }};
}

test('a completed conversation opens from memory while follow-up and confirmation sync in the background', async () => {
  const task = {session_id: SID_A, status: 'completed', content_stamp: 'done'};
  let resolveFollowup, resolveConfirmation;
  const followupResponse = new Promise(resolve => { resolveFollowup = resolve; });
  const confirmationResponse = new Promise(resolve => { resolveConfirmation = resolve; });
  const h = createFullBoardFixture({initialTasks: [task], fetchHandler: url => {
    if (url.endsWith('/followup')) return followupResponse;
    if (url.endsWith('/confirmation')) return confirmationResponse;
    return boardReply({});
  }});
  h.scope.messageCache.save(SID_A, [{role: 'assistant', text: '最新回复'}], 2, 'done');
  h.scope.navigateToTask(SID_A);
  assert.equal(h.renderSnapshots[0].serverCount, 1, 'the navigation call renders the cache synchronously');
  assert.equal(h.scope.serverMessages[0].text, '最新回复');
  assert.equal(h.getEl('sync-state').hidden, true);
  assert.equal(h.scope.sessionInitialSyncPending, false);
  assert.equal(h.scope.messagesLoading, false);
  assert.equal(messageRequests(h).length, 0);
  assert.ok(h.requests.some(({url}) => url === `/api/sessions/${SID_A}/followup`));
  assert.ok(h.requests.some(({url}) => url === `/api/sessions/${SID_A}/confirmation`));
  assert.equal(h.scope.followup, null);
  assert.equal(h.scope.confirmationBySession.has(SID_A), false);

  h.scope.navigateToTask(SID_A);
  assert.equal(messageRequests(h).length, 0, 'reopening the same fresh detail uses the cached messages too');
  resolveFollowup(boardReply({followup: {status: 'failed', error: 'retry needed', confirmation_pending: true}}));
  resolveConfirmation(boardReply({enabled: true}));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.scope.followup.confirmation_pending, true);
  assert.equal(h.scope.followup.error, 'retry needed');
  assert.equal(h.scope.confirmationBySession.get(SID_A).enabled, true);
  assert.equal(h.getEl('sync-state').hidden, true);
  assert.equal(messageRequests(h).length, 0);
});

test('a completed conversation keeps user source and skips fresh prefetch after leaving the detail', async () => {
  const task = {session_id: SID_A, status: 'completed', content_stamp: 'done'};
  const touches = [];
  const h = createFullBoardFixture({
    initialTasks: [task],
    store: {get: async () => null, touch: (...args) => touches.push(args)},
    fetchHandler: async url => boardReply(url.split('?')[0].endsWith('/messages')
      ? {messages: [{role: 'assistant', text: '最新回复'}], revision: 2, stamp: 'done'} : {}),
  });
  h.scope.navigateToTask(SID_A);
  await h.scope.messagesBusy;
  assert.equal(h.scope.messageCache.peek(SID_A).source, 'user');
  assert.equal(messageRequests(h).length, 1);
  h.scope.select(null);
  touches.length = 0;
  h.requests.length = 0;

  assert.equal(h.scope.prefetchSession(task), undefined, 'fresh user cache exits before starting an async prefetch');
  await h.scope.prefetchConversations();
  await h.scope.prefetchConversations();
  assert.equal(h.scope.messageCache.peek(SID_A).source, 'user');
  assert.deepEqual(touches, [], 'list prefetch never rewrites the fresh user metadata');
  assert.deepEqual(messageRequests(h), []);
});

test('completed details with a pending follow-up still refresh their messages', async () => {
  for (const followup of [{confirmation_pending: true}, ...['needs_approval', 'waiting_relay', 'waiting_session'].map(status => ({status}))]) {
    const task = {session_id: SID_A, status: 'completed', content_stamp: 'done'};
    const pending = JSON.stringify(followup);
    const h = createFullBoardFixture({initialTasks: [task], fetchHandler: url => boardReply(
      url.endsWith('/followup') ? {followup} : {unchanged: true, messages: [], revision: 2, stamp: 'done'},
    )});
    h.scope.messageCache.save(SID_A, [{role: 'assistant', text: '最新回复'}], 2, 'done');
    h.scope.navigateToTask(SID_A);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(messageRequests(h).length, 0, pending);

    h.requests.length = 0;
    h.scope.navigateToTask(SID_A);
    assert.ok(h.scope.messagesBusy, pending);
    await h.scope.messagesBusy;
    assert.equal(messageRequests(h).length, 1, pending);
    assert.ok(h.requests.some(({url}) => url === `/api/sessions/${SID_A}/followup`), pending);
  }
});

test('share guests do not prefetch sessions on row intent or list refresh', async () => {
  const task = {session_id: SID_A, status: 'completed', content_stamp: 'done'};
  const h = createFullBoardFixture({initialTasks: [task], fetchHandler: async () => boardReply({})});
  h.scope.isShareGuest = () => true;
  await h.scope.prefetchSessionIntent(SID_A);
  await h.scope.prefetchConversations([SID_A]);
  assert.equal(h.requests.length, 0);
});

test('a cold local detail retains unread until explicitly marked read after matching IndexedDB data', async () => {
  let loadFromDisk;
  const disk = new Promise((resolve) => { loadFromDisk = resolve; });
  const task = {session_id: SID_A, status: 'completed', unread: true, content_stamp: 'done'};
  const h = createFullBoardFixture({initialTasks: [task], store: {get: () => disk}, fetchHandler: async () => boardReply({})});
  const grace = trackLoadingGrace(h);
  h.getEl('messages').append(makeEl('previous-session'));
  h.scope.navigateToTask(SID_A);
  assert.equal(h.getEl('messages').children.length, 0, 'the previous detail is cleared immediately');
  assert.equal(grace.timers.size, 1);
  assert.equal(messageRequests(h).length, 0);
  assert.equal(h.getEl('sync-state').hidden, true);
  assert.equal(h.scope.messagesLoading, false);
  loadFromDisk({messages: [{role: 'assistant', text: '本地缓存的最新回复'}], revision: 3, stamp: 'done'});
  await h.scope.messagesBusy;
  assert.equal(h.scope.serverMessages[0].text, '本地缓存的最新回复');
  assert.ok(h.scope.messageCache.peek(SID_A).openedAt);
  assert.equal(grace.timers.size, 0, 'the fast disk hit clears the 100ms timer');
  assert.equal(grace.inserted.length, 0, 'the loading shell never appears');
  assert.equal(messageRequests(h).length, 0);
  assert.equal(h.requests.filter(({url, method}) => url === `/api/sessions/${SID_A}/read` && method === 'POST').length, 0);
  assert.equal(task.unread, true);
  await h.scope.markRead(SID_A);
  assert.equal(h.requests.filter(({url, method}) => url === `/api/sessions/${SID_A}/read` && method === 'POST').length, 1);
  assert.equal(task.unread, false);
  assert.equal(h.getEl('sync-state').hidden, true);
});

test('a slow IndexedDB read shows the loading shell after the grace period and a hit replaces it', async () => {
  let resolveDisk;
  const disk = new Promise(resolve => { resolveDisk = resolve; });
  const task = {session_id: SID_A, status: 'completed', content_stamp: 'done'};
  const h = createFullBoardFixture({initialTasks: [task], store: {get: () => disk}, fetchHandler: async () => boardReply({})});
  h.scope.renderConversation = h.renderConversation;
  const grace = trackLoadingGrace(h);
  h.scope.select(SID_A);
  assert.equal(grace.inserted.length, 0);
  grace.expire();
  assert.equal(h.getEl('messages').children[0].className, 'conv-loading-shell');
  resolveDisk({messages: [], revision: 1, stamp: 'done'});
  await h.scope.messagesBusy;
  assert.equal(h.scope.shownRevision, 1);
  assert.equal(grace.timers.size, 0);
  assert.ok(!h.getEl('messages').children.includes(grace.inserted[0]));
});

test('switching away cancels the grace period and late disk data cannot affect the new detail', async () => {
  let resolveDisk;
  const disk = new Promise(resolve => { resolveDisk = resolve; });
  const h = createFullBoardFixture({store: {get: () => disk}, fetchHandler: async () => boardReply({})});
  const grace = trackLoadingGrace(h);
  h.scope.select(SID_A);
  const cacheLoad = vm.runInContext('pendingCacheLoad.promise', h.scope);
  h.scope.messageCache.save(SID_B, [{role: 'assistant', text: 'B'}], 2, 'b');
  h.scope.tasks = [{session_id: SID_B, status: 'completed', content_stamp: 'b'}];
  h.scope.select(SID_B);
  assert.equal(grace.timers.size, 0);
  resolveDisk({messages: [{role: 'assistant', text: 'A'}], revision: 1, stamp: 'a'});
  assert.equal(await cacheLoad, false);
  assert.equal(h.scope.serverMessages[0].text, 'B');
  assert.equal(grace.inserted.length, 0);
});

test('a fast network response following a disk miss cancels the loading shell', async () => {
  const task = {session_id: SID_A, status: 'completed', content_stamp: 'done'};
  const h = createFullBoardFixture({initialTasks: [task], store: {get: async () => null}, fetchHandler: async () =>
    boardReply({messages: [{role: 'assistant', text: 'network'}], revision: 2, stamp: 'done'})});
  const grace = trackLoadingGrace(h);
  h.scope.select(SID_A);
  await h.scope.messagesBusy;
  assert.equal(h.scope.serverMessages[0].text, 'network');
  assert.equal(grace.timers.size, 0);
  assert.equal(grace.inserted.length, 0);
});

test('pointerdown starts a delta read that the click reuses while keeping cached messages visible', async () => {
  let resolvePrefetch;
  const delta = new Promise((resolve) => { resolvePrefetch = resolve; });
  const task = {session_id: SID_A, status: 'completed', content_stamp: 'done'};
  const h = createFullBoardFixture({initialTasks: [task], fetchHandler: () => delta});
  h.scope.messageCache.save(SID_A, [{role: 'user', text: '原消息'}, {role: 'assistant', text: '旧回复'}], 2, 'running');
  const row = h.scope.taskRow(task);
  row.dispatchEvent({type: 'mouseenter', sourceCapabilities: {firesTouchEvents: true}});
  assert.equal(h.requests.length, 0, 'touch-generated hover does not prefetch');
  row.dispatchEvent({type: 'pointerdown', button: 0, pointerType: 'touch', isPrimary: true});
  assert.equal(h.requests[0].url, `/api/sessions/${SID_A}/messages?since=2&ws=0&max_delta=80&tail_fallback=40&rev=2&stamp=running&pv=3`);

  row.dispatchEvent({type: 'click', preventDefault() {}});
  assert.equal(messageRequests(h).length, 1);
  assert.equal(h.scope.serverMessages[1].text, '旧回复');
  assert.equal(h.getEl('sync-state').hidden, true);
  resolvePrefetch(boardReply({start: 1, messages: [{role: 'assistant', text: '最新回复'}], revision: 2, stamp: 'done'}));
  await h.scope.messagesBusy;
  assert.equal(messageRequests(h).length, 1, 'the click did not repeat the prefetched request');
  assert.equal(h.scope.serverMessages[1].text, '最新回复', 'a new content stamp can replace a reply at the same revision and length');
  assert.equal(h.scope.messageCache.peek(SID_A).stamp, 'done');
  assert.equal(h.getEl('sync-state').hidden, true);
});

test('refresh caches held unread and active sessions, skips sleeping history and catches completion during a batch', async () => {
  const task = (session_id, status, content_stamp, last_activity_at, unread = false) =>
    ({session_id, status, content_stamp, last_activity_at, unread});
  const running = task(SID_B, 'running', 'b1', 50);
  const unread = task(SID_C, 'completed', 'c1', 40, true);
  const sleeping = [task(SID_A, 'completed', 'a2', 20), task(SID_D, 'completed', 'd2', 30)];
  let sessions = [running, unread, ...sleeping];
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const h = createFullBoardFixture({
    initialTasks: [running, unread, {...sleeping[0], status: 'running', content_stamp: 'a1'}, {...sleeping[1], content_stamp: 'd1'}],
    fetchHandler: async url => {
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) return boardReply({sessions});
      const id = url.split('/')[3];
      const stamp = sessions.find(entry => entry.session_id === id)?.content_stamp;
      if (url.includes('/messages')) await gate;
      return boardReply({messages: [], revision: 1, stamp});
    },
  });
  const messageIds = () => h.requests.filter(request => request.url.includes('/messages')).map(request => request.url.split('/')[3]);
  const settleUntil = async predicate => {
    for (let i = 0; i < 30 && !predicate(); i++) await new Promise(setImmediate);
    assert.ok(predicate(), 'background work must settle without an unbounded wait');
  };
  try {
    await h.scope.refreshOnce();
    await settleUntil(() => messageIds().includes(SID_C) && messageIds().includes(SID_B));
    assert.equal(h.scope.tasks.find(t => t.session_id === SID_C).unread, false);
    assert.equal(h.scope.tasks.find(t => t.session_id === SID_C)._unreadPrefetchHeld, true);
    assert.equal(h.scope.messageCache.peek(SID_C), null);
    assert.ok(h.scope.tasks.filter(t => t._unreadPrefetchHeld).length <= 2);
    assert.ok(!messageIds().includes(SID_A) && !messageIds().includes(SID_D), 'read completions never join background prefetch');

    sessions = [{...running, status: 'completed', content_stamp: 'b2', unread: true}, unread, ...sleeping];
    await h.scope.refreshOnce();
    await settleUntil(() => h.scope.tasks.find(t => t.session_id === SID_B)?._unreadPrefetchHeld === true);
    assert.equal(h.scope.tasks.find(t => t.session_id === SID_B).unread, false);
    assert.equal(h.scope.tasks.filter(t => t._unreadPrefetchHeld).length, 2);
  } finally {
    release();
  }
  await settleUntil(() => h.scope.messageCache.peek(SID_B)?.stamp === 'b2'
    && h.scope.messageCache.peek(SID_C)?.stamp === 'c1' && !h.scope.prefetching
    && h.scope.tasks.every(t => !('_unreadPrefetchHeld' in t)));
  for (const id of [SID_B, SID_C]) assert.equal(h.scope.tasks.find(t => t.session_id === id).unread, true);
  assert.ok(!messageIds().includes(SID_A) && !messageIds().includes(SID_D));
});

test('Mobile cross-device flow renders pending outbox immediately and bounds the wait for slow IndexedDB', async () => {
  const desktopPending = [{
    requestId: 'req-desktop-1',
    text: '桌面端刚发的指令',
    imageIds: [],
    images: [],
    quote: null, model: '', effort: '',
    state: 'delivered', stopped: false, error: '',
    baselineCount: 2, baselineMatches: 0, createdAt: 2000, updatedAt: 2000,
  }];
  const tasksPayload = [
    {session_id: SID_A, provider: 'antigravity', status: 'running', unread: false, last_activity_at: 3000, content_stamp: '200:running:o1', pending_outbox: desktopPending},
    {session_id: SID_B, provider: 'claude', status: 'running', unread: false, last_activity_at: 2900, content_stamp: '150:running'},
    {session_id: SID_C, provider: 'codex', status: 'completed', unread: true, last_activity_at: 2800, content_stamp: '120:completed'},
    {session_id: SID_D, provider: 'codex', status: 'completed', unread: false, last_activity_at: 2700, content_stamp: '110:completed'},
  ];

  const fastIdb = new Map([
    [SID_A, {messages: [{role: 'user', text: '旧消息'}, {role: 'assistant', text: '旧回复', phase: 'final_answer'}], revision: 2, stamp: '100:completed', savedAt: 1000}],
  ]);
  const fastStore = {
    async get(id) { return fastIdb.get(id) || null; },
    async put(id, entry) { fastIdb.set(id, entry); },
  };
  let releaseSlowIdb;
  const slowIdb = new Promise((resolve) => { releaseSlowIdb = resolve; });
  const slowStore = {
    async get(id) {
      const entry = fastIdb.get(id) || null;
      await slowIdb;
      return entry;
    },
    async put(id, entry) { fastIdb.set(id, entry); },
  };

  let sidAMessagesDelay = 20;
  let sidAMessagesBody = {
    messages: [
      {role: 'user', text: '旧消息'},
      {role: 'assistant', text: '旧回复', phase: 'final_answer'},
      {role: 'user', text: '桌面端刚发的指令', request_id: 'req-desktop-1'},
    ],
    revision: 5,
    stamp: '200:running',
    followup: {status: 'running', client_request_id: 'req-desktop-1'},
    outbox: [],
  };

  const h = createFullBoardFixture({
    mobile: true,
    store: fastStore,
    fetchHandler: async (url) => {
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) {
        return {ok: true, status: 200, text: async () => JSON.stringify({sessions: tasksPayload})};
      }
      if (url.startsWith(`/api/sessions/${SID_A}/messages`)) {
        await new Promise((r) => setTimeout(r, sidAMessagesDelay));
        return {ok: true, status: 200, text: async () => JSON.stringify(sidAMessagesBody)};
      }
      if (url.includes('/messages')) {
        const sid = url.split('/')[3];
        return {
          ok: true,
          status: 200,
          text: async () => JSON.stringify({
            messages: [{role: 'user', text: `msg-${sid}`}],
            revision: 2,
            stamp: tasksPayload.find((t) => t.session_id === sid)?.content_stamp,
            outbox: sid === SID_B ? [{
              requestId: 'req-b-1', text: 'B 排队消息', imageIds: [], images: [],
              quote: null, model: '', effort: '', state: 'queued', stopped: false, error: '',
              baselineCount: 1, baselineMatches: 0, createdAt: 2100, updatedAt: 2100,
            }] : [],
          }),
        };
      }
      return {ok: true, status: 200, text: async () => JSON.stringify({followup: null, outbox: []})};
    },
  });

  // 1) Mobile refreshOnce() hydrates pending_outbox in memory BEFORE tapping in
  await h.scope.refreshOnce();
  assert.equal(h.scope.optimisticItems(SID_A).length, 1, 'refreshOnce must populate optimisticBySession from task.pending_outbox');
  assert.equal(h.scope.optimisticItems(SID_A)[0].text, '桌面端刚发的指令');

  // 2) Prefetch runs on non-unread running/pending sessions too.
  await new Promise((r) => setTimeout(r, 80));
  const prefetchedSids = h.requests
    .filter((r) => r.url.includes('/messages'))
    .map((r) => r.url.split('/')[3]);
  assert.equal(prefetchedSids.length, 3, 'only unread and active sessions are prefetched');
  assert.deepEqual([...prefetchedSids].sort(), [SID_C, SID_A, SID_B].sort(), 'independent unread and active workers only fetch eligible sessions');
  assert.ok(!prefetchedSids.includes(SID_D), 'sleeping read history is not prefetched');
  assert.ok(prefetchedSids.includes(SID_A), 'must prefetch running/pending_outbox session even when unread===false');
  assert.ok(prefetchedSids.includes(SID_B), 'must prefetch running session even when unread===false');
  assert.ok(prefetchedSids.includes(SID_C), 'must prefetch unread session');
  assert.equal(h.scope.optimisticItems(SID_B).length, 1, 'prefetched /messages data.outbox must reconcile optimistic items');

  // Verify reconcileTasksPendingOutbox prunes landed fromOutbox items when pending_outbox clears and cached stamp matches
  h.scope.messageCache.save(SID_B, [{role: 'user', text: 'msg-b'}, {role: 'user', text: 'B 排队消息'}], 3, '151:completed');
  h.scope.reconcileTasksPendingOutbox([{session_id: SID_B, status: 'completed', content_stamp: '151:completed'}]);
  assert.equal(h.scope.optimisticItems(SID_B).length, 0, 'landed fromOutbox item must be pruned against matching cached stamp');

  // 3) Pending outbox renders synchronously while the cold cache read gets a brief head start.
  fastIdb.set(SID_A, {messages: [{role: 'user', text: '旧消息'}, {role: 'assistant', text: '旧回复', phase: 'final_answer'}], revision: 2, stamp: '100:completed', savedAt: 1000});
  h.scope.messageCache = h.scope.createMessageCache(slowStore, 30); // empty RAM, slow IDB
  h.scope.optimisticBySession.clear();
  h.requests.length = 0;
  h.renderSnapshots.length = 0;

  h.scope.select(SID_A, true);

  // Immediately after synchronous select(): Desktop's unlanded message is ALREADY rendered!
  assert.ok(h.renderSnapshots.length >= 1, 'select() with pending_outbox must render synchronously at 0ms');
  assert.equal(h.renderSnapshots[0].optimistic[0]?.text, '桌面端刚发的指令');

  assert.ok(!h.requests.some((r) => r.url.startsWith(`/api/sessions/${SID_A}/messages`)), 'the first read briefly waits for IndexedDB');
  const pendingCache = vm.runInContext('pendingCacheLoad.promise', h.scope);
  await h.scope.messagesBusy;
  assert.equal(h.requests.filter((r) => r.url.startsWith(`/api/sessions/${SID_A}/messages`)).length, 1, 'a slow cache cannot block the network read');
  assert.equal(h.scope.serverMessages.length, 3);
  assert.equal(h.scope.optimisticItems(SID_A).length, 0, 'landed message reconciled & pruned in single /messages RTT');
  assert.equal(h.scope.followup?.client_request_id, 'req-desktop-1', 'loadMessages must apply data.followup');
  releaseSlowIdb();
  await pendingCache;
  assert.equal(h.scope.serverMessages.length, 3, 'late IndexedDB resolution must NEVER overwrite fresh network messages');

  // 4) Tapping already-selected session via navigateToTask(SID_A) still triggers refreshMessages & refreshFollowup!
  h.requests.length = 0;
  h.scope.navigateToTask(SID_A, true);
  assert.ok(h.requests.some((r) => r.url.startsWith(`/api/sessions/${SID_A}/messages`)), 'navigateToTask on already-selected session must refresh messages');
  assert.ok(h.requests.some((r) => r.url === `/api/sessions/${SID_A}/followup`), 'navigateToTask on already-selected session must refresh followup');
});

test('resume() refreshes sessions and open conversation immediately (no 120ms delay), coalesces bursts, and reconnects zombie SSE (>20s without ping)', async () => {
  const createdSources = [];
  class FakeEventSource {
    constructor(url) {
      this.url = url;
      this.readyState = 1;
      this.closed = false;
      this.listeners = new Map();
      createdSources.push(this);
    }
    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    }
    emit(type, ev = {}) {
      for (const fn of this.listeners.get(type) || []) fn(ev);
    }
    close() { this.closed = true; this.readyState = 2; }
  }

  let fakeNow = 100_000;
  const h = createFullBoardFixture({
    initialTasks: [{session_id: SID_A, provider: 'codex', status: 'completed', content_stamp: '50:completed'}],
    EventSourceCtor: FakeEventSource,
    fetchHandler: async (url) => {
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) return {ok: true, status: 200, text: async () => JSON.stringify({sessions: h.scope.tasks})};
      if (url.includes('/messages')) return {ok: true, status: 200, text: async () => JSON.stringify({messages: [{role: 'user', text: 'hi'}], revision: 1, stamp: '50:completed'})};
      return {ok: true, status: 200, text: async () => JSON.stringify({followup: null, outbox: []})};
    },
  });
  h.scope.Date = Object.assign(function (...a) { return new Date(...a); }, {now: () => fakeNow});
  h.scope.selected = SID_A;

  h.scope.connectEvents();
  assert.equal(createdSources.length, 1);
  const src1 = createdSources[0];

  // Ping event refreshes lastEventAt so a live connection is NOT needlessly reconnected
  fakeNow += 15_000;
  src1.emit('ping', {data: '{}'});
  fakeNow += 10_000; // only 10s since last ping (< 20s)
  h.requests.length = 0;

  // Burst visibilitychange + focus + pageshow -> immediate 0ms microtask refresh (no 120ms wait!) and coalesced to 1
  h.docListeners.visibilitychange();
  h.winListeners.focus();
  h.winListeners.pageshow();
  await new Promise((r) => setTimeout(r, 20)); // well under 120ms!
  assert.equal(createdSources.length, 1, 'healthy SSE receiving ping within 20s must not reconnect');
  assert.equal(h.requests.filter((r) => (r.url === '/api/sessions' || r.url.startsWith('/api/sessions?'))).length, 1, 'resume burst must refresh /api/sessions once immediately');
  assert.ok(h.requests.some((r) => r.url.startsWith(`/api/sessions/${SID_A}/messages`)), 'resume must immediately refresh open session messages');
  assert.ok(h.requests.some((r) => r.url === `/api/sessions/${SID_A}/followup`), 'resume must immediately refresh open session followup');

  // Now simulate mobile background sleep > 20s with half-open zombie EventSource (readyState still 1!)
  fakeNow += 25_000;
  assert.equal(src1.readyState, 1);
  h.scope.resume();
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(createdSources.length, 2, 'zombie SSE silent for >20s must reconnect on resume()');
  assert.equal(src1.closed, true, 'old zombie EventSource must be closed before reconnecting');
  vm.runInContext('clearTimeout(pollTimer);clearTimeout(kickTimer);', h.scope);
});

test('Instant send UX: pre-uploaded photos reuse imageIds with 0ms upload on Send, fast sends suppress 发送中 flicker, and busy never shows misleading confirmation placeholder', async () => {
  let uploadCalls = 0;
  let postedBody = null;

  const h = createFullBoardFixture({
    initialTasks: [{session_id: SID_A, provider: 'claude', status: 'completed', content_stamp: '10:completed'}],
    fetchHandler: async (url, options = {}) => {
      if (url === `/api/sessions/${SID_A}/uploads`) {
        uploadCalls++;
        const idx = Number(options.body?.index ?? uploadCalls);
        return {ok: true, status: 201, text: async () => JSON.stringify({image_id: `pre-${idx}.webp`})};
      }
      if (url === `/api/sessions/${SID_A}/followup` && options.method === 'POST') {
        postedBody = JSON.parse(options.body);
        return {
          ok: true,
          status: 202,
          text: async () => JSON.stringify({
            ok: true,
            client_request_id: postedBody.client_request_id,
            queued: false,
            followup: {status: 'running', client_request_id: postedBody.client_request_id},
            outbox: [{
              requestId: postedBody.client_request_id,
              text: postedBody.prompt,
              imageIds: postedBody.image_ids,
              images: postedBody.image_ids.map((id, i) => ({url: `/api/sessions/${SID_A}/uploads/${id}`, alt: `图片 ${i + 1}`})),
              quote: null, model: '', effort: '',
              state: 'delivered', stopped: false, error: '',
              baselineCount: 0, baselineMatches: 0, createdAt: 1000, updatedAt: 1000,
            }],
          }),
        };
      }
      return {ok: true, status: 200, text: async () => JSON.stringify({sessions: h.scope.tasks})};
    },
  });

  h.scope.Tatai = {
    net: {
      upload: (path, file, type) => h.scope.fetch(path, {method: 'POST', headers: {'Content-Type': type}, body: file}),
    },
    computers: {activeId: () => 'local'},
  };
  h.scope.URL.createObjectURL = () => 'blob:pre';
  h.scope.currentApprovalAttempt = () => null;
  h.scope.renderSettings = () => {};
  h.scope.renderAntigravityTransportControl = () => {};
  h.scope.syncSettingChips = () => {};
  h.scope.providerName = () => 'Claude';
  h.scope.localBoard = () => true;
  h.scope.antigravitySidecarConnected = () => true;
  h.scope.antigravitySidecarTitle = () => 'Bridge';
  h.scope.claudeAppLink = () => '';
  vm.runInContext(legacy('photos.js', 'composer.js'), h.scope);
  h.scope.selected = SID_A;
  h.scope.busySlow = false;

  // 1) Selecting 2 photos immediately starts background pre-upload before clicking Send
  h.scope.addPhotos([
    {index: 0, name: 'shot1.png', type: 'image/png', size: 1024},
    {index: 1, name: 'shot2.png', type: 'image/png', size: 1024},
  ]);
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(uploadCalls, 2, 'addPhotos must eagerly pre-upload images in the background');
  assert.equal(h.scope.pendingPhotos[0].preUpload.imageId, 'pre-0.webp');
  assert.equal(h.scope.pendingPhotos[1].preUpload.imageId, 'pre-1.webp');

  // 2) Clicking Send reuses pre-uploaded imageIds with ZERO additional uploads!
  const item = {
    sessionId: SID_A,
    requestId: 'req-pre-1',
    text: '秒发带图消息',
    photos: [...h.scope.pendingPhotos],
    imageIds: [],
    state: 'pending',
    error: '',
    baselineCount: 0,
    baselineMatches: 0,
  };
  h.scope.optimisticItems(SID_A).push(item);
  const sendPromise = h.scope.sendFollowup(item);

  // Immediately at t=0ms during fast send: no jarring 发送中… text on bubble or button, and placeholder is NOT "确认后再发送…"
  assert.equal(item.sendingVisible, false, 'fast send suppresses 发送中… flicker during grace window');
  const sendingNode = h.scope.optimisticNode(item);
  assert.equal(sendingNode.children[0].children[1].textContent, '', 'bubble omits 发送中… during initial fast send');
  assert.equal(sendingNode.className.includes('has-send-status'), false);
  h.scope.renderClaudeComposer(h.scope.tasks[0], h.getEl('send'));
  assert.equal(h.getEl('send').textContent, '发送', 'send button avoids jarring 发送中… flicker during fast handoff');
  assert.doesNotMatch(h.getEl('prompt').placeholder, /确认后再发送/, 'busy sending must never show misleading confirmation placeholder');

  await sendPromise;
  assert.equal(uploadCalls, 2, 'Send must reuse pre-uploaded imageIds with zero duplicate uploads');
  assert.deepEqual(Array.from(postedBody.image_ids), ['pre-0.webp', 'pre-1.webp']);
  assert.equal(item.state, 'delivered');
});
