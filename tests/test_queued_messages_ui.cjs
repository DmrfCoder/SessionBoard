'use strict';

const assert = require('node:assert/strict');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy, page} = require('./harness/frontend.cjs');

function makeEl(tag, id = '') {
  const classes = new Set();
  const attrs = new Map();
  const listeners = new Map();
  const el = {
    tagName: String(tag || 'div').toUpperCase(),
    id,
    parentNode: null,
    children: [],
    dataset: {},
    style: {},
    textContent: '',
    innerHTML: '',
    value: '',
    title: '',
    href: '',
    src: '',
    alt: '',
    type: '',
    placeholder: '',
    hidden: false,
    disabled: false,
    checked: false,
    listeners,
    get className() { return [...classes].join(' '); },
    set className(v) {
      classes.clear();
      for (const c of String(v || '').split(/\s+/).filter(Boolean)) classes.add(c);
    },
    classList: {
      add(...cs) { for (const c of cs) classes.add(c); },
      remove(...cs) { for (const c of cs) classes.delete(c); },
      toggle(c, on) {
        const next = on === undefined ? !classes.has(c) : !!on;
        if (next) classes.add(c); else classes.delete(c);
        return next;
      },
      contains(c) { return classes.has(c); },
    },
    setAttribute(k, v) { attrs.set(String(k), String(v)); },
    getAttribute(k) { return attrs.has(String(k)) ? attrs.get(String(k)) : null; },
    removeAttribute(k) { attrs.delete(String(k)); },
    append(...nodes) {
      for (const n of nodes) {
        if (n && typeof n === 'object') {
          n.parentNode = el;
          el.children.push(n);
        }
      }
    },
    replaceChildren(...nodes) {
      el.children = [];
      el.append(...nodes);
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    focus() {},
    setSelectionRange() {},
    dispatch(type, extra = {}) {
      const ev = {
        type,
        target: el,
        defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() {},
        ...extra,
      };
      for (const fn of listeners.get(type) || []) fn(ev);
      return ev;
    },
    findAll(pred) {
      const out = [];
      const walk = node => {
        if (!node || typeof node !== 'object') return;
        if (pred(node)) out.push(node);
        for (const child of node.children || []) walk(child);
      };
      walk(el);
      return out;
    },
  };
  return el;
}

function createFixture() {
  const els = new Map();
  const getEl = id => {
    if (!els.has(id)) {
      const tag = id === 'prompt' ? 'textarea' : (id === 'confirm-before' ? 'input' : 'div');
      els.set(id, makeEl(tag, id));
    }
    return els.get(id);
  };
  // Pre-create queued panel DOM elements matching index.html
  getEl('queued-panel').hidden = true;
  getEl('queued-toggle');
  getEl('queued-count');
  getEl('queued-sub');
  getEl('queued-list');

  const requests = [];
  let postHandler = async () => ({ok: true, status: 200, body: {ok: true}});
  const attachedImages = [];
  let lightboxCalls = [];

  const task = {
    session_id: 'sess-queue-1',
    provider: 'antigravity',
    status: 'running',
    turn_id: 'turn-1',
  };

  const scope = {
    console,
    setTimeout,
    clearTimeout,
    URL: {revokeObjectURL() {}},
    tasks: [task],
    selected: 'sess-queue-1',
    draft: null,
    busy: false,
    busySlow: false,
    interruptBusy: false,
    interruptNotice: '',
    followup: {status: 'running', client_request_id: 'req-inflight'},
    queuedMessages: [],
    queuedCollapsed: false,
    queuedEditingId: null,
    queuedBusyId: null,
    questionGroups: [],
    quote: null,
    chosenModel: '',
    chosenEffort: '',
    settingsSignature: '',
    modelCatalog: [],
    pendingPhotos: [],
    serverMessages: [],
    confirmationBySession: new Map(),
    optimisticBySession: new Map(),
    optimisticItems(id) {
      if (!scope.optimisticBySession.has(id)) scope.optimisticBySession.set(id, []);
      return scope.optimisticBySession.get(id);
    },
    $: getEl,
    document: {
      createElement: tag => makeEl(tag),
      createTextNode: text => ({tagName: '#TEXT', textContent: text}),
      querySelector: () => null,
    },
    hostIcon: () => makeEl('span'),
    providerName: () => 'Antigravity',
    localBoard: () => true,
    realModelId: x => x || '',
    antigravityUsesCli: () => false,
    antigravitySidecarConnected: () => true,
    antigravitySidecarTitle: () => 'Tower',
    hookQueuedProvider: p => p === 'antigravity' || p === 'claude',
    renderSettings() {},
    renderAntigravityTransportControl() {},
    syncSettingChips() {},
    currentApprovalAttempt: () => null,
    renderConversation() {},
    refresh: async () => {},
    showTask() { scope.renderComposer(task); },
    attachManagedImage(img, container, url) {
      attachedImages.push({img, container, url});
      img.src = url;
    },
    openLightbox(src, alt) { lightboxCalls.push({src, alt}); },
    readJson: async res => res.json(),
    fetch: async (url, opts = {}) => {
      const body = opts.body ? JSON.parse(opts.body) : null;
      requests.push({url, method: opts.method || 'GET', body});
      const out = await postHandler(url, body);
      return {
        ok: out.ok !== false,
        status: out.status || 200,
        text: async () => JSON.stringify(out.body || {}),
        json: async () => out.body || {},
      };
    },
  };

  vm.createContext(scope);
  vm.runInContext(legacy('composer.js'), scope);

  return {
    scope,
    task,
    els,
    getEl,
    requests,
    attachedImages,
    lightboxCalls,
    setPostHandler(fn) { postHandler = fn; },
  };
}

test('queued panel renders multi-item queue with thumbnails, count badge, and collapse toggle', () => {
  const f = createFixture();
  f.scope.optimisticItems('sess-queue-1').push({
    requestId: 'req-q1',
    text: '第一条排队消息',
    photos: [{url: 'blob:local-photo-1', file: {name: 'shot1.png'}}],
    state: 'queued',
  });
  f.scope.queuedMessages = [
    {
      request_id: 'req-q1',
      text: '第一条排队消息',
      images: [{url: '/api/sessions/sess-queue-1/uploads/img1.png', alt: '图片 1'}],
    },
    {
      request_id: 'req-q2',
      text: '第二条排队消息',
      images: [{url: '/api/sessions/sess-queue-1/uploads/img2.png', alt: '图片 2'}],
    },
  ];
  f.scope.renderComposer(f.task);

  const panel = f.getEl('queued-panel');
  const listEl = f.getEl('queued-list');
  assert.equal(panel.hidden, false);
  assert.equal(f.getEl('queued-count').textContent, '2');
  assert.equal(f.getEl('queued-toggle').getAttribute('aria-expanded'), 'true');
  assert.equal(listEl.children.length, 2);

  // First item uses instant local blob URL; second item uses attachManagedImage for server URL.
  const firstThumbs = listEl.children[0].findAll(n => n.classList.contains('queued-thumb'));
  assert.equal(firstThumbs.length, 1);
  assert.equal(firstThumbs[0].children[0].src, 'blob:local-photo-1');
  firstThumbs[0].dispatch('click');
  assert.equal(f.lightboxCalls.length, 1);
  assert.equal(f.lightboxCalls[0].src, 'blob:local-photo-1');

  assert.equal(f.attachedImages.length, 1);
  assert.equal(f.attachedImages[0].url, '/api/sessions/sess-queue-1/uploads/img2.png');

  // Toggle collapse hides list and updates aria-expanded
  f.scope.toggleQueuedPanelCollapsed();
  assert.equal(panel.classList.contains('is-collapsed'), true);
  assert.equal(listEl.hidden, true);
  assert.equal(f.getEl('queued-toggle').getAttribute('aria-expanded'), 'false');
});

test('typing while agent is actively running switches send button to queue mode', () => {
  const f = createFixture();
  f.scope.followup = {status: 'running', client_request_id: 'req-live'};
  f.getEl('prompt').value = '';
  f.scope.renderComposer(f.task);
  assert.equal(f.getEl('send').dataset.mode, 'interrupt');
  assert.equal(f.getEl('send').textContent, '停止');

  f.getEl('prompt').value = '顺便检查一下移动端布局';
  f.scope.renderComposer(f.task);
  assert.equal(f.getEl('send').dataset.mode, 'send');
  assert.equal(f.getEl('send').textContent, '发送');
  assert.equal(f.getEl('send').disabled, false);

  // When a board-answerable question card is waiting, typing allows direct follow-up without stopping
  f.scope.questionGroups = [{id: 'q1', questions: [{id: 'q0', question: '选哪个？', options: ['A', 'B']}]}];
  f.getEl('prompt').value = '';
  f.scope.renderComposer(f.task);
  assert.match(f.getEl('prompt').placeholder, /不想选？可直接输入追问/);
  f.getEl('prompt').value = '都不选，直接按这个思路改';
  f.scope.renderComposer(f.task);
  assert.equal(f.getEl('send').dataset.mode, 'send');
  assert.equal(f.getEl('send').textContent, '发送');
  assert.equal(f.getEl('send').disabled, false);
});

test('queued panel inline edit, delete, and send-now actions invoke backend endpoints cleanly', async () => {
  const f = createFixture();
  f.task.supports_mid_turn_followup = true;
  f.scope.queuedMessages = [
    {request_id: 'req-q1001', text: '旧消息一', images: []},
    {request_id: 'req-q1002', text: '旧消息二', images: []},
  ];
  f.scope.renderComposer(f.task);

  // 1. Edit second queued item inline
  const row2 = f.getEl('queued-list').children[1];
  const editBtn = row2.findAll(n => n.dataset.queuedAct === 'edit')[0];
  assert.ok(editBtn);
  editBtn.dispatch('click');
  assert.equal(f.scope.queuedEditingId, 'req-q1002');
  const ta = f.getEl('queued-list').children[1].findAll(n => n.classList.contains('queued-edit-input'))[0];
  assert.ok(ta);
  assert.equal(ta.value, '旧消息二');
  ta.value = '修改后的消息二';
  ta.dispatch('input');

  // Polling re-render while editing must not wipe textarea draft
  f.scope.renderComposer(f.task);
  const taAfterPoll = f.getEl('queued-list').children[1].findAll(n => n.classList.contains('queued-edit-input'))[0];
  assert.equal(taAfterPoll.value, '修改后的消息二');

  f.setPostHandler(async (url, body) => {
    if (body && body.edit_queued) {
      return {
        ok: true,
        body: {
          ok: true,
          edited: body.edit_queued,
          followup: f.scope.followup,
          queued_messages: [
            {request_id: 'req-q1001', text: '旧消息一', images: []},
            {request_id: 'req-q1002', text: body.prompt, images: []},
          ],
        },
      };
    }
    if (body && body.send_now) {
      return {
        ok: true,
        body: {
          ok: true,
          promoted: body.send_now,
          mid_turn: true,
          dispatched: true,
          followup: f.scope.followup,
          queued_messages: [{request_id: 'req-q1001', text: '旧消息一', images: []}],
        },
      };
    }
    if (body && body.cancel) {
      return {
        ok: true,
        body: {
          ok: true,
          canceled: body.request_id,
          followup: f.scope.followup,
          queued_messages: [],
        },
      };
    }
    return {ok: true, body: {ok: true}};
  });

  const saveBtn = f.getEl('queued-list').children[1].findAll(n => n.classList.contains('queued-edit-save'))[0];
  saveBtn.dispatch('click');
  await new Promise(r => setImmediate(r));
  assert.deepEqual(f.requests[0], {
    url: '/api/sessions/sess-queue-1/followup',
    method: 'POST',
    body: {edit_queued: 'req-q1002', prompt: '修改后的消息二'},
  });
  assert.equal(f.scope.queuedEditingId, null);
  assert.equal(f.getEl('queued-list').children[1].findAll(n => n.classList.contains('queued-item-text'))[0].textContent, '修改后的消息二');

  // Send the edited item without stopping the running turn.
  f.scope.optimisticItems(f.task.session_id).push({
    requestId: 'req-q1002', text: '修改后的消息二', state: 'queued', willQueue: true,
  });
  const sendNowBtn = f.getEl('queued-list').children[1].findAll(n => n.dataset.queuedAct === 'send-now')[0];
  assert.equal(sendNowBtn.title, '直接追问（不停止当前任务）');
  assert.equal(sendNowBtn.getAttribute('aria-label'), sendNowBtn.title);
  assert.equal(f.getEl('queued-sub').textContent, '本轮结束后自动发送 · 可点右侧直接追问');
  sendNowBtn.dispatch('click');
  const sending = f.getEl('queued-list').children[1].findAll(n => n.dataset.queuedAct === 'send-now')[0];
  assert.equal(sending.title, '正在直接发送追问…');
  assert.equal(sending.getAttribute('aria-label'), sending.title);
  assert.equal(f.getEl('queued-sub').textContent, sending.title);
  await new Promise(r => setImmediate(r));
  assert.deepEqual(f.requests[1], {
    url: '/api/sessions/sess-queue-1/followup', method: 'POST', body: {send_now: 'req-q1002'},
  });
  assert.equal(f.requests.length, 2);
  assert.equal(f.scope.queuedMessages.length, 1);
  assert.equal(f.getEl('queued-list').children.length, 1);

  const delBtn = f.getEl('queued-list').children[0].findAll(n => n.dataset.queuedAct === 'delete')[0];
  delBtn.dispatch('click');
  await new Promise(r => setImmediate(r));
  assert.deepEqual(f.requests[2].body, {cancel: true, request_id: 'req-q1001'});
  assert.equal(f.scope.queuedMessages.length, 0);
  assert.equal(f.getEl('queued-panel').hidden, true);
});

test('queued actions redraw when the live session gains or loses mid-turn support', () => {
  const f = createFixture();
  f.scope.queuedMessages = [{request_id: 'req-q', text: '排队追问'}];
  const renderedActions = () => {
    f.scope.renderQueuedPanel(f.task);
    return f.getEl('queued-list').findAll(n => n.dataset.queuedAct).map(n => n.dataset.queuedAct);
  };
  assert.deepEqual(renderedActions(), ['edit', 'delete']);
  assert.equal(f.getEl('queued-sub').textContent, '本轮结束后自动发送（如需插队请先停止当前任务）');
  f.task.supports_mid_turn_followup = false;
  assert.deepEqual(renderedActions(), ['edit', 'delete']);
  f.task.supports_mid_turn_followup = true;
  assert.deepEqual(renderedActions(), ['send-now', 'edit', 'delete']);
  f.task.supports_mid_turn_followup = false;
  assert.deepEqual(renderedActions(), ['edit', 'delete']);

  f.task.status = 'stopped';
  f.scope.followup = {status: 'waiting_relay'};
  assert.deepEqual(renderedActions(), ['edit', 'delete']);
  f.scope.followup = null;
  assert.deepEqual(renderedActions(), ['send-now', 'edit', 'delete']);
});

test('stopped or completed sessions can send a residual queued message', async () => {
  for (const status of ['stopped', 'completed']) {
    const f = createFixture();
    f.task.status = status;
    f.scope.followup = null;
    f.scope.queuedMessages = [{request_id: 'req-q', text: '上轮排队消息'}];
    f.setPostHandler(async () => ({ok: true, body: {
      mid_turn: false, dispatched: true, queued_messages: [],
    }}));
    f.scope.renderQueuedPanel(f.task);
    const sendButton = () => f.getEl('queued-list').findAll(n => n.dataset.queuedAct === 'send-now')[0];
    assert.equal(sendButton().title, '发送这条排队消息');
    assert.equal(sendButton().getAttribute('aria-label'), sendButton().title);
    assert.equal(f.getEl('queued-sub').textContent, '当前任务已结束，可手动发送或编辑/删除');
    sendButton().dispatch('click');
    assert.equal(sendButton().title, '正在发送…');
    await new Promise(r => setImmediate(r));
    assert.deepEqual(f.requests, [{
      url: '/api/sessions/sess-queue-1/followup', method: 'POST', body: {send_now: 'req-q'},
    }]);
    assert.equal(f.scope.queuedMessages.length, 0);
    assert.equal(f.getEl('queued-panel').hidden, true);
  }
});

test('a mid-turn capability conflict reports the error and leaves the message queued', async () => {
  const f = createFixture();
  f.task.supports_mid_turn_followup = true;
  const queued = [{request_id: 'req-q', text: '排队追问'}];
  f.scope.queuedMessages = queued;
  const error = '当前对话不支持运行中直接追问，请等待本轮结束或先手动停止当前任务';
  f.setPostHandler(async () => ({ok: false, status: 409, body: {error}}));
  f.scope.renderQueuedPanel(f.task);
  f.getEl('queued-list').findAll(n => n.dataset.queuedAct === 'send-now')[0].dispatch('click');
  await new Promise(r => setImmediate(r));
  assert.deepEqual(f.requests, [{
    url: '/api/sessions/sess-queue-1/followup', method: 'POST', body: {send_now: 'req-q'},
  }]);
  assert.equal(f.getEl('followup-state').textContent, '发送排队消息失败：' + error);
  assert.deepEqual(f.scope.queuedMessages, queued);
  assert.equal(f.getEl('queued-list').children.length, 1);
});

test('compiled dashboard mounts #queued-panel above #composer-card with queued-panel styles', () => {
  const compiled = page();
  const qIdx = compiled.indexOf('id="queued-panel"');
  const cIdx = compiled.indexOf('id="composer-card"');
  assert.ok(qIdx > 0 && cIdx > 0 && qIdx < cIdx, '#queued-panel must sit directly above #composer-card');
  assert.match(compiled, /id="queued-sub"/);
  assert.match(compiled, /\.queued-panel\{/);
  assert.match(compiled, /\.queued-act-btn\{/);
});
