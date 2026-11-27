'use strict';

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

const NET_DOUBLE = `if(typeof Tatai==='undefined')globalThis.Tatai={net:{
  request:(path,init)=>fetch(path,init),
  upload:(path,body,type)=>fetch(path,{method:'POST',headers:{'Content-Type':type},body}),
  canStream:()=>typeof EventSource==='function',
  events:path=>new EventSource(boardPath(path)),
  image:(path,apply)=>{const url=typeof boardPath==='function'?boardPath(path):path;apply(url);return Promise.resolve(url)},
}};
if(typeof uiText!=='function')globalThis.uiText=(key,fallback,vars)=>{
  let text=typeof fallback==='string'?fallback:key;
  if(vars&&typeof vars==='object')text=text.replace(/\\{(\\w+)\\}/g,(_,k)=>(vars[k]!==undefined&&vars[k]!==null?String(vars[k]):''));
  return text;
};
`;

const code = NET_DOUBLE + [
  section('// Reading board replies: bounded JSON reads and readable errors.', '// Element lookup, the main containers'),
  section('// Host names and host-specific capabilities.', '// One row of the task list:'),
  section('// Message bubbles, unified tool-step lists', '// Markdown rendering with file'),
  section('// Sent follow-ups shown until', '// Keeping the open conversation and its questions'),
  section('// Follow-up state of the open session and sending a follow-up.', '// Refreshing the session list.'),
].join('\n');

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
  vm.runInContext(code, scope);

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

test('built dashboard.html places failed, uncertain, canceled, and moved items chronologically and keeps active items at bottom', () => {
  const f = createFixture({
    initialMessages: [
      {role: 'user', text: 'turn 1 user', timestamp: '2026-04-01T10:00:00Z'},
      {role: 'assistant', phase: 'final_answer', text: 'turn 1 reply', timestamp: '2026-04-01T10:01:00Z'},
      {role: 'user', text: 'turn 2 user', timestamp: '2026-04-01T10:05:00Z'},
      {role: 'assistant', phase: 'final_answer', text: 'turn 2 reply', timestamp: '2026-04-01T10:06:00Z'},
    ],
  });

  f.scope.optimisticItems('sess-order-1').push(
    {sessionId: 'sess-order-1', requestId: 'req-failed', text: 'failed', state: 'failed', error: 'err', baselineCount: 0, createdAt: tsSec('2026-04-01T10:02:00Z')},
    {sessionId: 'sess-order-1', requestId: 'req-uncertain', text: 'uncertain', state: 'uncertain', error: 'offline', baselineCount: 0, createdAt: tsSec('2026-04-01T10:03:00Z')},
    {sessionId: 'sess-order-1', requestId: 'req-sending', text: 'sending', state: 'sending', error: '', baselineCount: 4, createdAt: tsSec('2026-04-01T10:07:00Z')},
  );
  f.scope.renderConversation();

  assert.deepEqual(f.keys(), [
    'server-0',
    'server-1',
    'pending-req-failed',
    'pending-req-uncertain',
    'server-2',
    'server-3',
    'pending-req-sending',
  ]);
});

test('built dashboard.html supports retry advancement/rollback, plain-text 4xx failed classification, and uncertain timestamp/dismiss', async () => {
  const f = createFixture({
    initialMessages: [
      {role: 'user', text: 't1', timestamp: '2026-04-01T10:00:00Z'},
      {role: 'assistant', phase: 'final_answer', text: 'r1', timestamp: '2026-04-01T10:01:00Z'},
      {role: 'user', text: 't2', timestamp: '2026-04-01T10:05:00Z'},
    ],
  });
  const origTime = tsSec('2026-04-01T10:02:00Z');
  const failed = {
    sessionId: 'sess-order-1', requestId: 'req-old', text: 'old failed',
    photos: [], imageIds: [], state: 'failed', error: 'err', retryFreshId: true,
    fromServer: true, baselineCount: 2, baselineMatches: 0, createdAt: origTime,
  };
  f.scope.optimisticItems('sess-order-1').push(failed);
  f.scope.renderConversation();
  assert.deepEqual(f.keys(), ['server-0', 'server-1', 'pending-req-old', 'server-2']);

  f.setPost({httpOk: false, status: 403, rawText: 'Forbidden'});
  await f.scope.messages.children[2].children[0].children.find(c => c.className === 'retry-button').listeners.get('click')();
  assert.equal(failed.state, 'failed');
  assert.equal(failed.requestId, 'req-old');
  assert.equal(failed.createdAt, origTime);
  assert.equal(failed.baselineCount, 2);
  assert.deepEqual(f.keys(), ['server-0', 'server-1', 'pending-req-old', 'server-2']);

  const unc = {
    sessionId: 'sess-order-1', requestId: 'req-unc', text: 'uncertain msg',
    photos: [], imageIds: [], state: 'uncertain', error: '暂时连不上',
    fromServer: false, baselineCount: 0, createdAt: origTime,
  };
  f.scope.optimisticItems('sess-order-1').push(unc);
  const uncNode = f.scope.optimisticNode(unc);
  const head = uncNode.children[0];
  assert.equal(head.children[0].textContent, '使用者');
  assert.match(head.children[1].textContent, /^送达结果待核对：/);
  assert.equal(head.children[2].textContent, f.scope.dateTime.format(new Date(origTime * 1000)));
  assert.equal(head.children.filter(c => c.className === 'retry-button').length, 0);
  const dismissBtn = head.children.find(c => c.className === 'dismiss-button');
  assert.ok(dismissBtn);
  f.setPost(new Error('offline'));
  await dismissBtn.listeners.get('click')();
  assert.equal(f.scope.optimisticItems('sess-order-1').some(x => x.requestId === 'req-unc'), false);
});
