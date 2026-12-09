'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy} = require('./harness/frontend.cjs');

const ROOT = path.resolve(__dirname, '..');

function makeElement(tag) {
  const listeners = new Map();
  const el = {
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
    open: false,
    parentNode: null,
    listeners,
    classList: {
      classes: new Set(),
      add(c) { this.classes.add(c); },
      remove(c) { this.classes.delete(c); },
      contains(c) { return this.classes.has(c); },
      toggle(c, on) {
        if (on === undefined ? !this.classes.has(c) : on) this.classes.add(c);
        else this.classes.delete(c);
      },
    },
    get firstChild() { return this.children[0] || null; },
    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 ? (this.parentNode.children[idx + 1] || null) : null;
    },
    append(...nodes) {
      for (const child of nodes) {
        if (child && typeof child === 'object') {
          if (child.parentNode) child.remove();
          child.parentNode = this;
        }
        this.children.push(child);
      }
    },
    replaceChildren(...nodes) {
      for (const child of this.children) {
        if (child && typeof child === 'object') child.parentNode = null;
      }
      this.children = [];
      this.append(...nodes);
    },
    insertBefore(node, ref) {
      if (node.parentNode) node.remove();
      node.parentNode = this;
      if (!ref) {
        this.children.push(node);
        return node;
      }
      const idx = this.children.indexOf(ref);
      if (idx < 0) this.children.push(node);
      else this.children.splice(idx, 0, node);
      return node;
    },
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    },
    querySelector(selector) {
      const cls = selector.startsWith('.') ? selector.slice(1) : null;
      const walk = (node) => {
        for (const child of node.children || []) {
          if (!child || typeof child !== 'object') continue;
          if (cls && (child.className || '').split(/\s+/).includes(cls)) return child;
          const found = walk(child);
          if (found) return found;
        }
        return null;
      };
      return walk(this);
    },
    querySelectorAll(selector) {
      const out = [];
      const walk = (node) => {
        for (const child of node.children || []) {
          if (!child || typeof child !== 'object') continue;
          if (selector === 'button' && child.tag === 'button') out.push(child);
          walk(child);
        }
      };
      walk(this);
      return out;
    },
    addEventListener(type, fn) { listeners.set(type, fn); },
    setAttribute() {},
  };
  return el;
}

function createFixture({provider = 'antigravity', taskStatus = 'completed', initialMessages = []} = {}) {
  const messagesEl = makeElement('div');
  const requests = [];
  let seq = 0;
  let nextPost = {httpOk: true, status: 202, body: {ok: true, client_request_id: 'req-fresh-1', queued: false}};
  let getPayload = {followup: null, outbox: []};
  let latestCalls = 0;

  const task = {
    session_id: 'sess-order-1',
    provider,
    status: taskStatus,
  };

  const scope = {
    AbortController, setTimeout, clearTimeout, Date, Math, Number, String, Array, JSON, Map, Set, Object, Promise, Error, Intl,
    URL: {revokeObjectURL(u) { scope.revoked.push(u); }},
    revoked: [],
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit', timeZone: 'UTC'}),
    boardBase: '',
    boardPath: p => p,
    selected: 'sess-order-1',
    tasks: [task],
    selectedProvider: () => provider,
    assistantLabel(label, _prov, process) { label.textContent = process ? '过程记录' : '最终回复'; },
    renderMarkdown(el, src) { el.textContent = src; },
    finalOnly: false,
    serverMessages: initialMessages.slice(),
    messageNodes: new Map(),
    messages: messagesEl,
    empty: text => Object.assign(makeElement('div'), {className: 'detail-empty', textContent: text}),
    conversationScroller: {
      beforeRender() {},
      afterRender() {},
      latest() { latestCalls++; },
    },
    optimisticBySession: new Map(),
    followup: null,
    busy: false,
    interruptNotice: '',
    chosenModel: '',
    chosenEffort: '',
    settingsSignature: '',
    showTaskCalls: 0,
    showTask() { scope.showTaskCalls++; },
    $: () => makeElement('div'),
    newRequestId: () => `req-fresh-${++seq}`,
    document: {
      createElement: makeElement,
      createTextNode: text => ({tag: '#text', textContent: text}),
    },
    fetch: async (url, options = {}) => {
      const method = options.method || 'GET';
      const parsedBody = options.body && typeof options.body === 'string' ? JSON.parse(options.body) : null;
      requests.push({method, url, body: parsedBody});
      if (method === 'POST') {
        const res = typeof nextPost === 'function' ? await nextPost(parsedBody, url) : nextPost;
        if (res instanceof Error) throw res;
        const rawText = res.rawText !== undefined ? res.rawText : JSON.stringify(res.body);
        return {
          ok: res.httpOk !== false,
          status: res.status !== undefined ? res.status : (res.httpOk === false ? 400 : 200),
          text: async () => rawText,
          json: async () => JSON.parse(rawText),
        };
      }
      if (getPayload instanceof Error) throw getPayload;
      return {
        ok: true,
        status: 200,
        text: async () => JSON.stringify(getPayload),
        json: async () => getPayload,
      };
    },
  };

  vm.createContext(scope);
  vm.runInContext(legacy('api.js', 'hosts.js', 'messages.js', 'outbox.js', 'conversation.js', 'followups.js'), scope);

  return {
    scope,
    task,
    requests,
    get latestCalls() { return latestCalls; },
    keys: () => scope.messages.children.map(n => n.dataset.scrollKey),
    setPost(res) { nextPost = res; },
    setGet(payload) { getPayload = payload; },
  };
}

const tsSec = iso => Date.parse(iso) / 1000;

test('failed, uncertain, canceled, and moved optimistic items stay at chronological positions while active items stay at bottom', () => {
  const f = createFixture({
    initialMessages: [
      {role: 'user', text: 'turn 1 user', timestamp: '2026-04-01T10:00:00Z'},
      {role: 'assistant', phase: 'final_answer', text: 'turn 1 reply', timestamp: '2026-04-01T10:01:00Z'},
      {role: 'user', text: 'turn 2 user', timestamp: '2026-04-01T10:05:00Z'},
      {role: 'assistant', phase: 'final_answer', text: 'turn 2 reply', timestamp: '2026-04-01T10:06:00Z'},
      {role: 'user', text: 'turn 3 user', timestamp: '2026-04-01T10:10:00Z'},
      {role: 'assistant', phase: 'final_answer', text: 'turn 3 reply', timestamp: '2026-04-01T10:11:00Z'},
    ],
  });

  const opt = f.scope.optimisticItems('sess-order-1');
  opt.push(
    {sessionId: 'sess-order-1', requestId: 'req-failed', text: 'failed at 10:02', state: 'failed', error: 'err', baselineCount: 2, createdAt: tsSec('2026-04-01T10:02:00Z')},
    {sessionId: 'sess-order-1', requestId: 'req-uncertain', text: 'uncertain at 10:03', state: 'uncertain', error: '暂时连不上', baselineCount: 2, createdAt: tsSec('2026-04-01T10:03:00Z')},
    {sessionId: 'sess-order-1', requestId: 'req-canceled', text: 'canceled at 10:07', state: 'canceled', stopped: true, error: '', baselineCount: 4, createdAt: tsSec('2026-04-01T10:07:00Z')},
    {sessionId: 'sess-order-1', requestId: 'req-moved', text: 'moved at 10:08', state: 'moved', movedTo: 'sess-other', error: '', baselineCount: 4, createdAt: tsSec('2026-04-01T10:08:00Z')},
    {sessionId: 'sess-order-1', requestId: 'req-active-sending', text: 'sending now', state: 'sending', error: '', baselineCount: 6, createdAt: tsSec('2026-04-01T10:12:00Z')},
    {sessionId: 'sess-order-1', requestId: 'req-active-queued', text: 'queued now', state: 'queued', error: '', baselineCount: 6, createdAt: tsSec('2026-04-01T10:13:00Z')},
  );

  f.scope.renderConversation();

  assert.deepEqual(f.keys(), [
    'server-0',
    'server-1',
    'pending-req-failed',
    'pending-req-uncertain',
    'server-2',
    'server-3',
    'pending-req-canceled',
    'pending-req-moved',
    'server-4',
    'server-5',
    'pending-req-active-sending',
    'pending-req-active-queued',
  ]);

  // Out-of-order optimistic array (active item before settled item, later active before earlier active) still renders chronologically
  const fOut = createFixture({
    initialMessages: [
      {role: 'user', text: 't1', timestamp: '2026-04-01T10:00:00Z'},
      {role: 'assistant', phase: 'final_answer', text: 'r1', timestamp: '2026-04-01T10:01:00Z'},
      {role: 'user', text: 't2', timestamp: '2026-04-01T10:05:00Z'},
    ],
  });
  fOut.scope.optimisticItems('sess-order-1').push(
    {sessionId: 'sess-order-1', requestId: 'req-act-2', text: 'sending later', state: 'sending', error: '', baselineCount: 3, createdAt: tsSec('2026-04-01T10:09:00Z')},
    {sessionId: 'sess-order-1', requestId: 'req-act-1', text: 'delivered earlier', state: 'delivered', error: '', baselineCount: 3, createdAt: tsSec('2026-04-01T10:08:00Z')},
    {sessionId: 'sess-order-1', requestId: 'req-old-unc', text: 'uncertain earlier', state: 'uncertain', error: 'err', baselineCount: 2, createdAt: tsSec('2026-04-01T10:02:00Z')},
  );
  fOut.scope.renderConversation();
  assert.deepEqual(fOut.keys(), [
    'server-0',
    'server-1',
    'pending-req-old-unc',
    'server-2',
    'pending-req-act-1',
    'pending-req-act-2',
  ]);

  // Mock messages without timestamps fall back cleanly to baselineCount
  const fMock = createFixture({
    initialMessages: [
      {role: 'user', text: 'u1'},
      {role: 'assistant', phase: 'final_answer', text: 'a1'},
      {role: 'user', text: 'u2'},
    ],
  });
  fMock.scope.optimisticItems('sess-order-1').push(
    {sessionId: 'sess-order-1', requestId: 'req-mock-fail', text: 'failed', state: 'failed', error: 'e', baselineCount: 2, createdAt: 1000},
    {sessionId: 'sess-order-1', requestId: 'req-mock-act', text: 'sending', state: 'sending', error: '', baselineCount: 3, createdAt: 2000},
  );
  fMock.scope.renderConversation();
  assert.deepEqual(fMock.keys(), ['server-0', 'server-1', 'pending-req-mock-fail', 'server-2', 'pending-req-mock-act']);
});

test('chronological placement handles cold-load baselineCount=0 with real timestamps, same-second tie breaking, and preserves isLive on trailing server process group', () => {
  // Cold load: failed item was sent while baselineCount=0 before /messages loaded
  const f = createFixture({
    taskStatus: 'running',
    initialMessages: [
      {role: 'user', text: 'no-ts early msg'},
      {role: 'user', text: 'turn 1 user', timestamp: '2026-04-01T10:00:00Z'},
      {role: 'assistant', phase: 'final_answer', text: 'turn 1 reply', timestamp: '2026-04-01T10:01:00Z'},
      {role: 'user', text: 'turn 2 user', timestamp: '2026-04-01T10:05:00Z'},
      {role: 'assistant', phase: 'commentary', text: 'running tool', timestamp: '2026-04-01T10:05:30Z'},
    ],
  });
  f.scope.optimisticItems('sess-order-1').push({
    sessionId: 'sess-order-1',
    requestId: 'req-cold-zero',
    text: 'failed during cold load',
    state: 'uncertain',
    error: '暂时连不上',
    baselineCount: 0,
    createdAt: tsSec('2026-04-01T10:02:00Z'),
  });
  f.scope.renderConversation();

  assert.deepEqual(f.keys(), [
    'server-0',
    'server-1',
    'server-2',
    'pending-req-cold-zero',
    'server-3',
    'server-4',
  ]);
  const lastServerNode = f.scope.messages.children.at(-1);
  assert.equal(lastServerNode.dataset.scrollKey, 'server-4');
  assert.equal(lastServerNode.dataset.live, '1', 'trailing server process group must retain isLive=true');

  // Same-second tie (±1s) broken by baselineCount
  const fTie = createFixture({
    initialMessages: [
      {role: 'user', text: 'm0', timestamp: '2026-04-01T10:00:00Z'},
      {role: 'assistant', phase: 'final_answer', text: 'm1', timestamp: '2026-04-01T10:01:00Z'},
      {role: 'user', text: 'm2', timestamp: '2026-04-01T10:01:00Z'},
      {role: 'assistant', phase: 'final_answer', text: 'm3', timestamp: '2026-04-01T10:05:00Z'},
    ],
  });
  fTie.scope.optimisticItems('sess-order-1').push({
    sessionId: 'sess-order-1',
    requestId: 'req-tie',
    text: 'failed right after m1',
    state: 'failed',
    error: 'boom',
    baselineCount: 2,
    createdAt: tsSec('2026-04-01T10:01:00Z') + 0.4,
  });
  fTie.scope.renderConversation();
  assert.deepEqual(fTie.keys(), [
    'server-0',
    'server-1',
    'pending-req-tie',
    'server-2',
    'server-3',
  ]);
});

test('retrying an older failed item advances it to bottom, while 409 or upload failure rolls back timestamp and position', async () => {
  const f = createFixture({
    initialMessages: [
      {role: 'user', text: 't1', timestamp: '2026-04-01T10:00:00Z'},
      {role: 'assistant', phase: 'final_answer', text: 'r1', timestamp: '2026-04-01T10:01:00Z'},
      {role: 'user', text: 't2', timestamp: '2026-04-01T10:05:00Z'},
      {role: 'assistant', phase: 'final_answer', text: 'r2', timestamp: '2026-04-01T10:06:00Z'},
    ],
  });

  const origTime = tsSec('2026-04-01T10:02:00Z');
  const oldFailed = {
    sessionId: 'sess-order-1',
    requestId: 'req-old-1',
    text: '需要重试的旧追问',
    photos: [],
    imageIds: [],
    quote: null,
    model: '',
    effort: '',
    state: 'failed',
    error: 'cli exited',
    retryFreshId: true,
    fromServer: true,
    baselineCount: 2,
    baselineMatches: 0,
    createdAt: origTime,
  };
  f.scope.optimisticItems('sess-order-1').push(oldFailed);
  f.scope.renderConversation();

  // Initially sits historically between turn 1 and turn 2
  assert.deepEqual(f.keys(), ['server-0', 'server-1', 'pending-req-old-1', 'server-2', 'server-3']);

  // Click retry -> server rejects with 409 while in flight; observe it moved to bottom while sending, then rolled back!
  let keysDuringPost = null;
  let baselineDuringPost = null;
  let createdAtDuringPost = null;
  f.setPost(async () => {
    keysDuringPost = f.keys();
    baselineDuringPost = oldFailed.baselineCount;
    createdAtDuringPost = oldFailed.createdAt;
    return {httpOk: false, status: 409, body: {error: '已有一条追问在执行'}};
  });

  const failedNode = f.scope.messages.children[2];
  const retryBtn = failedNode.children[0].children.find(c => c.className === 'retry-button');
  assert.ok(retryBtn);
  await retryBtn.listeners.get('click')();

  assert.equal(f.latestCalls, 1, 'retry must scroll to bottom via conversationScroller.latest()');
  assert.deepEqual(keysDuringPost, ['server-0', 'server-1', 'server-2', 'server-3', 'pending-req-fresh-1']);
  assert.equal(baselineDuringPost, 4);
  assert.ok(createdAtDuringPost > origTime + 1000, 'retry advances createdAt to current time');

  // After 409 rejection, rolled back to original historical position, timestamp, baseline, and requestId
  assert.equal(oldFailed.requestId, 'req-old-1');
  assert.equal(oldFailed.createdAt, origTime);
  assert.equal(oldFailed.baselineCount, 2);
  assert.equal(oldFailed.baselineMatches, 0);
  assert.equal(oldFailed.state, 'failed');
  assert.deepEqual(f.keys(), ['server-0', 'server-1', 'pending-req-old-1', 'server-2', 'server-3']);

  // Upload failure during retry also rolls back createdAt, baselineCount, baselineMatches, and position
  oldFailed.photos = [{type: 'image/png', file: new Uint8Array([1, 2]), url: 'blob:retry-up'}];
  f.setPost((_body, url) => url.includes('/uploads')
    ? {httpOk: false, status: 500, body: {error: '磁盘已满'}}
    : {httpOk: true, status: 202, body: {ok: true, client_request_id: 'x'}});
  await f.scope.messages.children[2].children[0].children.find(c => c.className === 'retry-button').listeners.get('click')();
  assert.equal(oldFailed.requestId, 'req-old-1');
  assert.equal(oldFailed.createdAt, origTime);
  assert.equal(oldFailed.baselineCount, 2);
  assert.equal(oldFailed.baselineMatches, 0);
  assert.equal(oldFailed.state, 'failed');
  assert.deepEqual(f.keys(), ['server-0', 'server-1', 'pending-req-old-1', 'server-2', 'server-3']);
  oldFailed.photos = [];

  // Now retry succeeds -> stays at bottom with new requestId, timestamp, and baselineCount
  f.setPost(body => ({
    httpOk: true,
    status: 202,
    body: {
      ok: true,
      client_request_id: body.client_request_id,
      queued: false,
      followup: {status: 'running', client_request_id: body.client_request_id},
      outbox: [{
        requestId: body.client_request_id,
        text: oldFailed.text,
        imageIds: [],
        images: [],
        quote: null,
        model: '',
        effort: '',
        state: 'delivered',
        stopped: false,
        error: '',
        baselineCount: 4,
        baselineMatches: 0,
        createdAt: Date.now() / 1000,
        updatedAt: Date.now() / 1000,
      }],
    },
  }));
  const retryBtn2 = f.scope.messages.children[2].children[0].children.find(c => c.className === 'retry-button');
  await retryBtn2.listeners.get('click')();

  assert.equal(oldFailed.state, 'delivered');
  assert.equal(oldFailed.baselineCount, 4);
  assert.ok(oldFailed.createdAt > origTime + 1000);
  assert.deepEqual(f.keys(), ['server-0', 'server-1', 'server-2', 'server-3', 'pending-req-fresh-3']);
});

test('plain-text 4xx gateway rejection becomes failed (not uncertain) and rolls back retry metadata, while 502 HTML and network error remain uncertain', async () => {
  const f = createFixture({
    provider: 'antigravity',
    initialMessages: [
      {role: 'user', text: 't1', timestamp: '2026-04-01T10:00:00Z'},
      {role: 'assistant', phase: 'final_answer', text: 'r1', timestamp: '2026-04-01T10:01:00Z'},
      {role: 'user', text: 't2', timestamp: '2026-04-01T10:05:00Z'},
    ],
  });

  // 403 plain-text rejection on retry -> failed, NOT uncertain, and rolls back createdAt/baselineCount/requestId
  const origTime = tsSec('2026-04-01T10:02:00Z');
  const item403 = {
    sessionId: 'sess-order-1',
    requestId: 'req-403-orig',
    text: '会被 403 拒绝',
    photos: [],
    imageIds: [],
    state: 'failed',
    error: 'old err',
    retryFreshId: true,
    fromServer: true,
    baselineCount: 2,
    baselineMatches: 0,
    createdAt: origTime,
  };
  f.scope.optimisticItems('sess-order-1').push(item403);
  f.setPost({httpOk: false, status: 403, rawText: 'Forbidden'});
  await f.scope.sendFollowup(item403);

  assert.equal(item403.state, 'failed', 'plain-text 403 must be failed, not uncertain');
  assert.equal(item403.requestId, 'req-403-orig');
  assert.equal(item403.createdAt, origTime);
  assert.equal(item403.baselineCount, 2);
  assert.equal(item403.retryFreshId, true);

  // 502 HTML reverse proxy timeout on initial send -> uncertain (server may have received it)
  const item502 = {
    sessionId: 'sess-order-1',
    requestId: 'req-502',
    text: '502 网关超时',
    photos: [],
    imageIds: [],
    state: 'pending',
    error: '',
    baselineCount: 3,
    createdAt: tsSec('2026-04-01T10:06:00Z'),
  };
  f.scope.optimisticItems('sess-order-1').push(item502);
  f.setPost({httpOk: false, status: 502, rawText: '<html>502 Bad Gateway</html>'});
  await f.scope.sendFollowup(item502);
  assert.equal(item502.state, 'uncertain', '502 HTML must remain uncertain');
});

test('message timestamps include the date in the time formatter’s time zone', () => {
  const {scope} = createFixture();
  scope.dateTime = new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit', timeZone: 'Asia/Shanghai'});
  const cases = [
    ['2026-12-07T16:15:00Z', '2026-12-08T03:47:00Z', '今天 11:47'],
    ['2026-12-08T16:15:00Z', '2026-12-08T03:47:00Z', '昨天 11:47'],
    ['2026-12-09T16:15:00Z', '2026-12-08T03:47:00Z', '12-08 11:47'],
    ['2026-01-07T03:15:00Z', '2026-01-05T01:05:00Z', '01-05 09:05'],
    ['2026-12-08T03:15:00Z', '2025-12-08T03:47:00Z', '12-08 11:47'],
    ['2025-12-31T16:15:00Z', '2025-12-31T03:47:00Z', '昨天 11:47'],
    ['2024-02-29T16:15:00Z', '2024-02-29T03:47:00Z', '昨天 11:47'],
  ];
  for (const [now, timestamp, expected] of cases) {
    assert.equal(scope.formatMessageTime(timestamp, Date.parse(now)), expected, timestamp);
  }
  assert.equal(scope.formatMessageTime('invalid'), '');

  scope.dateTime = new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit', timeZone: 'America/New_York'});
  assert.equal(scope.formatMessageTime('2026-03-08T16:00:00Z', Date.parse('2026-03-09T04:30:00Z')), '昨天 12:00');

  const localNow = new Date(2026, 11, 8, 23).getTime();
  const localMessage = new Date(2026, 11, 8, 11, 47).getTime();
  scope.dateTime = {format: () => '11:47'};
  assert.equal(scope.formatMessageTime(localMessage, localNow), '今天 11:47');
  scope.dateTime = {format: () => ''};
  assert.equal(scope.formatMessageTime(localMessage, localNow), '');
});

test('sending and synchronized user messages use the same date and time', () => {
  const {scope} = createFixture();
  const timestamp = '2020-01-05T09:05:00Z';
  const item = {text: '消息', state: 'sending', createdAt: Date.parse(timestamp)};
  const pending = scope.optimisticNode(item);
  const synced = scope.messageNode({role: 'user', text: item.text, timestamp});
  assert.equal(pending.querySelector('.message-time').textContent, '01-05 09:05');
  assert.equal(synced.querySelector('.message-time').textContent, '01-05 09:05');
  scope.formatMessageTime = undefined;
  assert.equal(scope.optimisticNode(item).querySelector('.message-time').textContent, '09:05');
});

test('uncertain bubble renders timestamp and working dismiss-button without retry-button, works offline when !fromServer, and does not disable nextStepNode', async () => {
  const f = createFixture({provider: 'antigravity'});
  const created = tsSec('2020-04-01T14:25:00Z');
  const localUncertain = {
    sessionId: 'sess-order-1',
    requestId: 'req-unc-local',
    text: '离线待核对消息',
    photos: [{url: 'blob:local-1', file: {name: 'a.png'}}],
    imageIds: [],
    state: 'uncertain',
    error: '暂时连不上这台 Mac 上的看板',
    fromServer: false,
    baselineCount: 0,
    createdAt: created,
  };
  f.scope.optimisticItems('sess-order-1').push(localUncertain);

  const node = f.scope.optimisticNode(localUncertain);
  const head = node.children[0];
  assert.equal(head.children[0].tag, 'strong');
  assert.equal(head.children[0].textContent, '使用者');
  assert.match(head.children[1].textContent, /^送达结果待核对：暂时连不上/);
  // Timestamp span rendered after state
  assert.equal(head.children[2].tag, 'span');
  assert.equal(head.children[2].textContent, '04-01 14:25');
  // No retry button on uncertain, YES dismiss button
  assert.equal(head.children.filter(c => c.className === 'retry-button').length, 0);
  const dismissBtn = head.children.find(c => c.className === 'dismiss-button');
  assert.ok(dismissBtn && dismissBtn.textContent === '移除');

  // nextStepNode must NOT be disabled by uncertain or moved items
  const nextStep = f.scope.nextStepNode({ask: '继续吗？', actions: [{label: '继续'}]});
  assert.equal(nextStep.children[1].children[0].disabled, false, 'uncertain item must not disable next-step buttons');

  // Offline dismiss on purely local (!fromServer) uncertain item still removes it cleanly and revokes blob URL
  f.setPost(new Error('Network offline'));
  await dismissBtn.listeners.get('click')();
  assert.equal(f.scope.optimisticItems('sess-order-1').length, 0);
  assert.deepEqual(f.scope.revoked, ['blob:local-1']);

  // Also check moved item does not disable nextStepNode
  f.scope.optimisticItems('sess-order-1').push({
    sessionId: 'sess-order-1',
    requestId: 'req-moved-1',
    text: '已转出',
    state: 'moved',
    movedTo: 'sess-2',
    createdAt: created,
  });
  const nextStepMoved = f.scope.nextStepNode({ask: '继续吗？', actions: [{label: '继续'}]});
  assert.equal(nextStepMoved.children[1].children[0].disabled, false, 'moved item must not disable next-step buttons');

  // Server-backed uncertain item requires server ack (fails gracefully when offline)
  const serverUncertain = {
    sessionId: 'sess-order-1',
    requestId: 'req-unc-srv',
    text: '远端待核对',
    photos: [],
    imageIds: [],
    state: 'uncertain',
    error: '待核对',
    fromServer: true,
    baselineCount: 0,
    createdAt: created,
  };
  f.scope.optimisticItems('sess-order-1').push(serverUncertain);
  const srvDismiss = f.scope.optimisticNode(serverUncertain).children[0].children.find(c => c.className === 'dismiss-button');
  f.setPost(new Error('Network offline'));
  await srvDismiss.listeners.get('click')();
  assert.equal(f.scope.optimisticItems('sess-order-1').some(x => x.requestId === 'req-unc-srv'), true, 'server-backed item stays if dismiss POST fails');

  // Succeeds when server returns 200
  f.setPost({httpOk: true, status: 200, body: {ok: true, dismissed: 'req-unc-srv'}});
  f.setGet({followup: null, outbox: []});
  await srvDismiss.listeners.get('click')();
  assert.equal(f.scope.optimisticItems('sess-order-1').some(x => x.requestId === 'req-unc-srv'), false);
});

test('compiled CSS in assets/dashboard.html prevents flex-shrink vertical text wrapping in optimistic .message-head while allowing .message-send-state to wrap', () => {
  const builtHtml = fs.readFileSync(path.join(ROOT, 'assets/dashboard.html'), 'utf8');
  const styleMatch = /<style>([\s\S]*?)<\/style>/.exec(builtHtml);
  assert.ok(styleMatch, 'built assets/dashboard.html must contain an inline <style> block');

  const topCss = styleMatch[1]
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/@(?:media|keyframes)[^{]*\{(?:[^{}]*\{[^}]*\})*[^}]*\}/g, '');

  const declsBySelector = new Map();
  const normSel = sel => sel.trim().replace(/\s*>\s*/g, '>').replace(/\s+/g, ' ');
  const ruleRe = /([^{}]+)\{([^{}]*)\}/g;
  let match;
  while ((match = ruleRe.exec(topCss))) {
    const selectors = match[1].split(',').map(normSel).filter(Boolean);
    const props = match[2].split(';').map(s => s.trim()).filter(Boolean);
    for (const sel of selectors) {
      let map = declsBySelector.get(sel);
      if (!map) {
        map = new Map();
        declsBySelector.set(sel, map);
      }
      for (const decl of props) {
        const colon = decl.indexOf(':');
        if (colon < 0) continue;
        const prop = decl.slice(0, colon).trim().toLowerCase();
        const value = decl.slice(colon + 1).trim();
        map.set(prop, value);
      }
    }
  }

  const getDecls = selector => {
    const map = declsBySelector.get(normSel(selector));
    assert.ok(map, `compiled CSS must define top-level rule for ${selector}`);
    return map;
  };

  for (const selector of [
    '.message-head strong',
    '.retry-button',
    '.dismiss-button',
    '.message.optimistic .message-head>span:not(.message-send-state)',
  ]) {
    const decls = getDecls(selector);
    assert.equal(decls.get('flex-shrink'), '0', `${selector} must set flex-shrink:0`);
    assert.equal(decls.get('white-space'), 'nowrap', `${selector} must set white-space:nowrap`);
  }

  const optHead = getDecls('.message.optimistic .message-head');
  assert.equal(optHead.get('max-width'), '100%', '.message.optimistic .message-head must set max-width:100%');
  assert.equal(optHead.get('align-items'), 'baseline', '.message.optimistic .message-head must set align-items:baseline');

  const sendState = getDecls('.message-send-state');
  assert.equal(sendState.get('min-width'), '0', '.message-send-state must set min-width:0');
  assert.equal(sendState.get('overflow-wrap'), 'anywhere', '.message-send-state must set overflow-wrap:anywhere');
  assert.equal(sendState.get('line-height'), '1.45', '.message-send-state must set line-height:1.45');
});
