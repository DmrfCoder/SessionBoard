const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {test} = require('node:test');

const html = fs.readFileSync(process.env.DASHBOARD_HTML || 'assets/dashboard.html', 'utf8');
function section(start, end) {
  const a = html.indexOf(start), b = html.indexOf(end, a);
  assert.ok(a >= 0 && b > a, `Missing slice: ${start} -> ${end}`);
  return html.slice(a, b);
}

function makeEl(tag) {
  const listeners = new Map();
  return {
    tag,
    children: [],
    dataset: {},
    className: '',
    textContent: '',
    title: '',
    href: '',
    src: '',
    alt: '',
    hidden: false,
    disabled: false,
    listeners,
    classList: {
      classes: new Set(),
      add(c) { this.classes.add(c); },
      remove(c) { this.classes.delete(c); },
      toggle(c, on) { if (on === undefined ? !this.classes.has(c) : on) this.classes.add(c); else this.classes.delete(c); },
    },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; },
    addEventListener(type, fn) { listeners.set(type, fn); },
    setAttribute() {},
  };
}

function createFollowupFixture({provider = 'antigravity', serverResponses = [], initialServerMessages = []} = {}) {
  const task = {
    session_id: 'sess-sync-1',
    native_session_id: 'a1b2c3d4-0000-4000-8000-000000000001',
    provider,
    status: 'completed',
    content_stamp: '100:completed:o1:100.000000:abcd1234',
  };
  const requests = [];
  let getPayload = {followup: null, outbox: []};
  let nextPost = {httpOk: true, status: 202, body: {ok: true, client_request_id: 'req-retry-2', queued: false}};
  let seq = 0;

  const scope = {
    AbortController, setTimeout, clearTimeout, Date, Math, Number, String, Array, JSON, Map, Set, Object, Promise, Error,
    URL: {revokeObjectURL(u) { scope.revoked.push(u); }},
    revoked: [],
    boardBase: '/board',
    boardPath: p => '/board' + p,
    selected: 'sess-sync-1',
    selectionGeneration: 1,
    draft: null,
    quote: null,
    tasks: [task],
    serverMessages: initialServerMessages.slice(),
    shownRevision: -1,
    followup: null,
    busy: false,
    interruptBusy: false,
    pendingPhotos: [],
    interruptNotice: '',
    chosenModel: '',
    chosenEffort: '',
    settingsSignature: '',
    pendingRead: false,
    renders: 0,
    showTaskCalls: 0,
    savedCache: [],
    confirmationBySession: new Map(),
    optimisticBySession: new Map(),
    questionGroups: [],
    messages: makeEl('div'),
    empty: text => Object.assign(makeEl('div'), {textContent: text}),
    messageCache: {save: (...args) => scope.savedCache.push(args)},
    markRead() {},
    $: () => makeEl('div'),
    document: {createElement: makeEl, createTextNode: text => ({tag: '#text', textContent: text})},
    renderConversation() { scope.renders++; },
    showTask() { scope.showTaskCalls++; },
    newRequestId: () => `req-fresh-${++seq}`,
    fetch: async (url, options = {}) => {
      const method = options.method || 'GET';
      const parsedBody = options.body && typeof options.body === 'string' ? JSON.parse(options.body) : null;
      requests.push({method, url, body: parsedBody});
      if (url.includes('/messages')) {
        const next = serverResponses.shift();
        assert.ok(next, `Unexpected /messages fetch: ${url}`);
        return {ok: true, status: 200, text: async () => JSON.stringify(next), json: async () => next};
      }
      if (method === 'POST') {
        const res = typeof nextPost === 'function' ? nextPost(parsedBody, url) : nextPost;
        return {
          ok: res.httpOk !== false,
          status: res.status || (res.httpOk === false ? 400 : 200),
          text: async () => JSON.stringify(res.body),
          json: async () => res.body,
        };
      }
      return {ok: true, status: 200, text: async () => JSON.stringify(getPayload), json: async () => getPayload};
    },
  };

  const code = [
    section('  async function fetchBoardJson(', '  const $=id=>'),
    section('  async function readJson(', '  function newDraftId('),
    section('  // Splice a /messages reply', '  function idbConversationStore('),
    section('  function providerName(', '  // Running:'),
    section('  function claudeSettings(', '  function antigravityModelName('),
    section('  function landedCount(', '  function renderConversation('),
    section('  // One conversation request at a time', '  // Changes are pushed'),
    section('  function syncText(', '  // Unread sessions that changed'),
    section('  async function refreshFollowup(', '  function refresh(){'),
    section('  async function sendFollowup(', '  function newRequestId('),
  ].join('\n');

  vm.createContext(scope);
  vm.runInContext(
    'var shownStamp=null,messagesAbort=null,messagesBusy=null,messagesAgain=false,fullReload=false,syncFailed=false,staleSince=0,lastMessagesAt=0;',
    scope
  );
  vm.runInContext(code, scope);

  return {
    scope,
    requests,
    setGet(payload) { getPayload = payload; },
    setPost(res) { nextPost = res; },
  };
}

test('Desktop tab with empty local optimisticBySession renders Mobile failed outbox bubble with images, retry_of, and dismiss', async () => {
  const f = createFollowupFixture({provider: 'antigravity'});
  const mobilePrompt = '但是现在的推广没有突出视频转菜谱的功能，会不会无法突出 APP 的所有特色功能';
  const quote = {role: 'assistant', text: '推广文案初稿'};
  f.setGet({
    followup: {status: 'failed', client_request_id: 'req-mob-1', error: 'Eligibility check failed'},
    outbox: [{
      requestId: 'req-mob-1',
      text: mobilePrompt,
      imageIds: ['photo-abc.png'],
      images: [{url: '/api/sessions/sess-sync-1/uploads/photo-abc.png', alt: '图片 1'}],
      quote,
      model: 'gemini-4-neon-high',
      effort: 'high',
      state: 'failed',
      stopped: false,
      error: 'Eligibility check failed',
      baselineCount: 2,
      baselineMatches: 0,
      createdAt: 1000,
      updatedAt: 1001,
    }],
  });

  // Desktop starts with zero local optimistic items
  assert.equal(f.scope.optimisticItems('sess-sync-1').length, 0);
  await f.scope.refreshFollowup();

  const items = f.scope.optimisticItems('sess-sync-1');
  assert.equal(items.length, 1);
  assert.equal(f.scope.renders, 1, 'reconciling server outbox must trigger renderConversation');

  const node = f.scope.optimisticNode(items[0]);
  const head = node.children[0];
  const bubble = node.children[1];
  assert.equal(head.children[1].textContent, '发送失败：Eligibility check failed');
  const retryBtn = head.children.find(c => c.className === 'retry-button');
  const dismissBtn = head.children.find(c => c.className === 'dismiss-button');
  assert.ok(retryBtn && retryBtn.textContent === '重试');
  assert.ok(dismissBtn && dismissBtn.textContent === '移除');

  // Verify quote preview & server-hosted image fallback render on the second device
  assert.match(bubble.children[0].children[0].textContent, /推广文案初稿/);
  assert.equal(bubble.children[1].textContent, mobilePrompt);
  const attachments = bubble.children[2];
  assert.equal(attachments.className, 'attachments');
  assert.equal(attachments.children[0].href, '/board/api/sessions/sess-sync-1/uploads/photo-abc.png');
  assert.equal(attachments.children[0].children[0].src, '/board/api/sessions/sess-sync-1/uploads/photo-abc.png');

  // Clicking [重试] posts with retry_of='req-mob-1', fresh client_request_id, reusing image_ids without re-uploading
  f.setPost(body => ({
    httpOk: true,
    status: 202,
    body: {ok: true, client_request_id: body.client_request_id, queued: false},
  }));
  f.setGet({
    followup: {status: 'running', client_request_id: 'req-fresh-1'},
    outbox: [{
      requestId: 'req-fresh-1',
      text: mobilePrompt,
      imageIds: ['photo-abc.png'],
      images: [{url: '/api/sessions/sess-sync-1/uploads/photo-abc.png', alt: '图片 1'}],
      quote,
      model: 'gemini-4-neon-high',
      effort: 'high',
      state: 'delivered',
      stopped: false,
      error: '',
      baselineCount: 2,
      baselineMatches: 0,
      createdAt: 1005,
      updatedAt: 1005,
    }],
  });

  await retryBtn.listeners.get('click')();
  const postCall = f.requests.find(r => r.method === 'POST');
  assert.ok(postCall, 'retry click must POST /followup');
  assert.equal(postCall.url, '/api/sessions/sess-sync-1/followup');
  assert.equal(postCall.body.retry_of, 'req-mob-1');
  assert.equal(postCall.body.client_request_id, 'req-fresh-1');
  assert.deepEqual(
    Array.from(postCall.body.image_ids),
    ['photo-abc.png']
  );
  assert.deepEqual(JSON.parse(JSON.stringify(postCall.body.quote)), quote);
  assert.equal(postCall.body.model, 'gemini-4-neon-high');
  assert.equal(postCall.body.effort, 'high');
  assert.equal(f.requests.filter(r => r.url.includes('/uploads')).length, 0, 'must reuse already uploaded imageIds');
  assert.equal(f.scope.optimisticItems('sess-sync-1')[0].state, 'delivered');

  // Clicking [移除] on a failed item posts {dismiss: requestId} and removes it locally
  f.setGet({
    followup: {status: 'failed', client_request_id: 'req-fresh-1', error: 'again'},
    outbox: [{
      requestId: 'req-fresh-1', text: mobilePrompt, imageIds: [], images: [], quote: null,
      model: '', effort: '', state: 'failed', stopped: false, error: 'again',
      baselineCount: 2, baselineMatches: 0, createdAt: 1005, updatedAt: 1006,
    }],
  });
  await f.scope.refreshFollowup();
  const failedNode = f.scope.optimisticNode(f.scope.optimisticItems('sess-sync-1')[0]);
  const dismiss2 = failedNode.children[0].children.find(c => c.className === 'dismiss-button');
  f.setPost({httpOk: true, status: 200, body: {ok: true, dismissed: 'req-fresh-1'}});
  f.setGet({followup: {status: 'dismissed'}, outbox: []});
  await dismiss2.listeners.get('click')();
  const dismissPost = f.requests.filter(r => r.method === 'POST').at(-1);
  assert.deepEqual(dismissPost.body, {dismiss: 'req-fresh-1'});
  // Verify canceled/stopped bubble renders .dismiss-button without .retry-button, and dismisses cleanly
  f.setGet({
    followup: {status: 'canceled', client_request_id: 'req-canceled-1'},
    outbox: [{
      requestId: 'req-canceled-1', text: '已取消的追问', imageIds: [], images: [], quote: null,
      model: '', effort: '', state: 'canceled', stopped: true, error: '',
      baselineCount: 2, baselineMatches: 0, createdAt: 1010, updatedAt: 1011,
    }],
  });
  await f.scope.refreshFollowup();
  const canceledNode = f.scope.optimisticNode(f.scope.optimisticItems('sess-sync-1')[0]);
  const canceledHead = canceledNode.children[0];
  assert.equal(canceledHead.children[1].textContent, '已停止');
  assert.equal(canceledHead.children.filter(c => c.className === 'retry-button').length, 0);
  const canceledDismiss = canceledHead.children.find(c => c.className === 'dismiss-button');
  assert.ok(canceledDismiss && canceledDismiss.textContent === '移除');
  assert.equal(canceledDismiss.title, '从所有设备移除这条未执行的追问记录');
  f.setPost({httpOk: true, status: 200, body: {ok: true, dismissed: 'req-canceled-1'}});
  f.setGet({followup: {status: 'dismissed'}, outbox: []});
  await canceledDismiss.listeners.get('click')();
  assert.deepEqual(f.requests.filter(r => r.method === 'POST').at(-1).body, {dismiss: 'req-canceled-1'});
  assert.equal(f.scope.optimisticItems('sess-sync-1').length, 0);
});

test('reconcileOutbox preserves local sending/uncertain/pre-submit failed items while syncing cross-device removals', async () => {
  const f = createFollowupFixture({provider: 'claude'});
  const list = f.scope.optimisticItems('sess-sync-1');
  list.push(
    {
      sessionId: 'sess-sync-1', requestId: 'req-srv-1', text: '远端失败项', photos: [{url: 'blob:1', file: {name: 'a.png'}}],
      imageIds: [], images: [], state: 'failed', error: 'err', fromServer: true, createdAt: 10,
    },
    {
      sessionId: 'sess-sync-1', requestId: 'req-local-sending', text: '本端发送中', photos: [],
      imageIds: [], images: [], state: 'sending', error: '', createdAt: 20,
    },
    {
      sessionId: 'sess-sync-1', requestId: 'req-local-uncertain', text: '网络待核对', photos: [],
      imageIds: [], images: [], state: 'uncertain', error: '网络中断', createdAt: 30,
    },
    {
      sessionId: 'sess-sync-1', requestId: 'req-local-pre-fail', text: '上传图片前本地失败', photos: [],
      imageIds: [], images: [], state: 'failed', error: '图片上传失败', fromServer: false, createdAt: 40,
    },
  );

  // Another device retried req-srv-1 -> replaced by req-srv-2 on server
  f.setGet({
    followup: {status: 'running', client_request_id: 'req-srv-2'},
    outbox: [{
      requestId: 'req-srv-2', text: '远端失败项', imageIds: [], images: [], quote: null,
      model: '', effort: '', state: 'delivered', stopped: false, error: '',
      baselineCount: 0, baselineMatches: 0, createdAt: 15, updatedAt: 15,
    }],
  });
  await f.scope.refreshFollowup();

  assert.deepEqual(
    Array.from(f.scope.optimisticItems('sess-sync-1'), x => x.requestId),
    ['req-srv-2', 'req-local-sending', 'req-local-uncertain', 'req-local-pre-fail']
  );
  assert.deepEqual(f.scope.revoked, ['blob:1'], 'removed server-acknowledged item revokes local blob URLs');

  // Verify 409 pre-acceptance rejection on retry restores requestId + retryFreshId and next retry still carries retry_of
  const f409 = createFollowupFixture({provider: 'antigravity'});
  f409.setGet({
    followup: {status: 'failed', client_request_id: 'req-keep-old', error: 'fail'},
    outbox: [{
      requestId: 'req-keep-old', text: '需要重试', imageIds: [], images: [], quote: null,
      model: '', effort: '', state: 'failed', stopped: false, error: 'fail',
      baselineCount: 0, baselineMatches: 0, createdAt: 100, updatedAt: 101,
    }],
  });
  await f409.scope.refreshFollowup();
  const oldItem = f409.scope.optimisticItems('sess-sync-1')[0];
  const retry409 = f409.scope.optimisticNode(oldItem).children[0].children.find(c => c.className === 'retry-button');
  f409.setPost({httpOk: false, status: 409, body: {error: '已有一条追问在排队、执行或等待确认'}});
  await retry409.listeners.get('click')();
  assert.equal(oldItem.requestId, 'req-keep-old', '409 rejection must preserve original requestId for future retry_of');
  assert.equal(oldItem.retryOf, '');
  assert.equal(oldItem.retryFreshId, true);
  assert.equal(oldItem.state, 'failed');
  f409.setPost(body => ({httpOk: true, status: 202, body: {ok: true, client_request_id: body.client_request_id, queued: false}}));
  f409.setGet({followup: {status: 'running', client_request_id: 'req-fresh-2'}, outbox: []});
  await f409.scope.sendFollowup(oldItem);
  const secondRetryPost = f409.requests.filter(r => r.method === 'POST').at(-1);
  assert.equal(secondRetryPost.body.retry_of, 'req-keep-old');
  assert.notEqual(secondRetryPost.body.client_request_id, 'req-keep-old');

  // Verify /uploads failure during retry also rolls back requestId + retryOf + retryFreshId
  const fUp = createFollowupFixture({provider: 'antigravity'});
  const upItem = {
    sessionId: 'sess-sync-1', requestId: 'req-up-old', text: '带图重试',
    photos: [{type: 'image/png', file: new Uint8Array([1, 2]), url: 'blob:2'}],
    imageIds: [], images: [], quote: null, model: '', effort: '',
    state: 'failed', error: 'fail', retryFreshId: true, fromServer: true, createdAt: 100,
  };
  fUp.scope.optimisticItems('sess-sync-1').push(upItem);
  fUp.setPost((_body, url) => url.includes('/uploads')
    ? {httpOk: false, status: 500, body: {error: '磁盘已满'}}
    : {httpOk: true, status: 202, body: {ok: true, client_request_id: 'x'}});
  await fUp.scope.sendFollowup(upItem);
  assert.equal(upItem.requestId, 'req-up-old');
  assert.equal(upItem.retryOf, '');
  assert.equal(upItem.retryFreshId, true);
  assert.equal(upItem.state, 'failed');
});

test('mergeMessages verifies prefix_sig (including emojis) and triggers full reload on earlier CLI splice', async () => {
  const initial = [
    {role: 'user', text: '你好🚀'},
    {role: 'assistant', reply_source: 'app', phase: 'final_answer', text: '收到'},
    {role: 'user', text: '第二步'},
    {role: 'assistant', reply_source: 'app', phase: 'final_answer', text: '完成第二步'},
  ];
  const splicedFull = [
    initial[0],
    initial[1],
    {role: 'user', text: 'CLI 续写', via_cli: true},
    {role: 'assistant', reply_source: 'cli', phase: 'final_answer', text: 'CLI 回复', via_cli: true},
    initial[2],
    initial[3],
  ];

  const f = createFollowupFixture({
    initialServerMessages: initial,
    serverResponses: [
      // First incremental ?since=4 returns a mismatched prefix_sig because CLI spliced at index 2
      {
        start: 4,
        total: 6,
        revision: 6,
        prefix_sig: '4:14:u,aaf,u,acf',
        messages: splicedFull.slice(4),
        stamp: '200:completed',
      },
      // Automatic full reload without ?since= heals the conversation
      {
        revision: 6,
        messages: splicedFull,
        stamp: '200:completed',
      },
    ],
  });

  // Verify JS prefixSig matches Python transcript_prefix_sig exactly (UTF-16 emoji length)
  assert.equal(f.scope.prefixSig(initial.slice(0, 2)), '2:6:u,aaf');
  assert.deepEqual(
    Array.from(f.scope.mergeMessages(initial, {start: 2, prefix_sig: '2:6:u,aaf', messages: [{role: 'user', text: '新'}]})),
    [initial[0], initial[1], {role: 'user', text: '新'}]
  );
  assert.equal(
    f.scope.mergeMessages(initial, {start: 2, prefix_sig: '2:99:u,aaf', messages: []}),
    null,
    'mismatched prefix_sig must return null'
  );

  // Trigger refreshMessages() -> detects mismatch -> automatically retries full reload!
  await f.scope.refreshMessages();
  assert.deepEqual(
    f.requests.map(r => r.url),
    ['/api/sessions/sess-sync-1/messages?since=4', '/api/sessions/sess-sync-1/messages']
  );
  assert.equal(f.scope.serverMessages.length, 6);
  assert.equal(f.scope.serverMessages[2].text, 'CLI 续写');
  assert.equal(f.scope.savedCache.at(-1)[1].length, 6, 'messageCache updates with healed full transcript');

  // Verify IndexedDB cache version bumped to 5 and .dismiss-button styled
  assert.match(html, /indexedDB\.open\('session-board-conversations',5\)/);
  assert.match(html, /\.dismiss-button\{/);
});
