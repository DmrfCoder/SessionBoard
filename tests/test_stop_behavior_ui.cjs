'use strict';

const assert = require('node:assert/strict');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy} = require('./harness/frontend.cjs');

function makeNode(tag) {
  return {
    tag,
    children: [],
    dataset: {},
    className: '',
    textContent: '',
    title: '',
    value: '',
    href: '',
    hidden: false,
    disabled: false,
    checked: false,
    listeners: new Map(),
    classList: {
      classes: new Set(),
      add(c) { this.classes.add(c); },
      remove(c) { this.classes.delete(c); },
      toggle(c, on) {
        if (on === undefined ? !this.classes.has(c) : on) this.classes.add(c);
        else this.classes.delete(c);
      },
    },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    addEventListener(type, fn) { this.listeners.set(type, fn); },
    setAttribute() {},
  };
}

class FakeOption {
  constructor(text, value) {
    this.tag = 'option';
    this.text = text;
    this.value = value;
  }
}

function createFixture(provider = 'antigravity', taskValues = {}, options = {}) {
  const controls = new Map();
  const $ = (id) => {
    if (!controls.has(id)) controls.set(id, makeNode('control'));
    return controls.get(id);
  };
  const task = {
    session_id: 'session-stop-1',
    native_session_id: '2b3c4d5e-0000-4000-8000-0000000000bb',
    provider,
    status: 'running',
    ...taskValues,
  };
  const requests = [];
  let refreshCount = 0;
  let showTaskCount = 0;
  let fetchHandler = options.fetchHandler || (async (url, opts = {}) => {
    requests.push({url, method: opts.method || 'GET', body: opts.body ? JSON.parse(opts.body) : null});
    return {
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ok: true, canceled: true, notice: '已取消停止请求。'}),
    };
  });
  const scope = {
    Option: FakeOption,
    location: {hostname: '127.0.0.1'},
    boardBase: '',
    selected: task.session_id,
    draft: null,
    quote: null,
    tasks: [task],
    followup: options.followup || null,
    busy: false,
    interruptBusy: false,
    pendingPhotos: [],
    interruptNotice: '',
    chosenModel: '',
    chosenEffort: '',
    settingsSignature: '',
    modelCatalog: [],
    antigravityStatus: {transport_mode: 'app', sidecar_connected: true},
    transportSwitching: false,
    confirmationBySession: new Map(),
    questionGroups: options.questionGroups || [],
    serverMessages: [],
    document: {
      createElement: makeNode,
      createTextNode: (text) => ({tag: '#text', textContent: text}),
      querySelectorAll: () => [],
    },
    hostIcon: () => makeNode('icon'),
    $,
    fetch: (url, opts) => fetchHandler(url, opts),
    showTask() {
      showTaskCount++;
      scope.renderComposer(scope.tasks.find((t) => t.session_id === scope.selected));
    },
    async refresh() {
      refreshCount++;
      if (options.onRefresh) await options.onRefresh(scope, task);
    },
    sendDraft() {},
    renderPendingPhotos() {},
    promptDrafts: {save() {}, load() { return ''; }},
    schedulePromptResize() {},
    renderConversation() {},
    conversationScroller: {latest() {}},
    sendFollowup() {},
    optimisticItems() { return []; },
    newRequestId() { return 'req-1'; },
    landedCount() { return 0; },
  };
  const code = legacy(
    'api.js',
    'settings.js',
    'hosts.js',
    'composer.js',
    'composer-bindings.js',
    'approval.js',
  );
  vm.createContext(scope);
  vm.runInContext(code, scope);
  return {
    scope,
    task,
    $,
    requests,
    refreshCount: () => refreshCount,
    showTaskCount: () => showTaskCount,
    setFetch(fn) { fetchHandler = fn; },
  };
}

test('Antigravity desktop_awaiting_question shows enabled 停止 when empty and enabled 发送 when typed', () => {
  const f = createFixture('antigravity', {
    status: 'running',
    desktop_awaiting_question: true,
  }, {
    questionGroups: [{
      kind: 'antigravity',
      id: 'desktop-1',
      desktop_only: true,
      questions: [{id: 'q0', question: '继续？', options: [{label: '是'}]}],
    }],
  });
  const action = f.$('send');
  f.scope.renderClaudeComposer(f.task, action);
  assert.equal(action.dataset.mode, 'interrupt');
  assert.equal(action.textContent, '停止');
  assert.equal(action.disabled, false);
  assert.equal(action.classList.classes.has('stop-mode'), true);

  f.$('prompt').value = '等下顺便跑下测试';
  f.scope.renderClaudeComposer(f.task, action);
  assert.equal(action.dataset.mode, 'send');
  assert.equal(action.textContent, '发送');
  assert.equal(action.disabled, false);
});

test('Claude local needs_input without questionGroups stays stoppable when empty, switches to 发送 when typed, and stays stoppable with board questionGroups', () => {
  const fLocal = createFixture('claude', {status: 'running', needs_input: true}, {questionGroups: []});
  const action = fLocal.$('send');
  fLocal.scope.renderClaudeComposer(fLocal.task, action);
  assert.equal(action.dataset.mode, 'interrupt');
  assert.equal(action.textContent, '停止');
  assert.equal(action.disabled, false);
  assert.equal(action.classList.classes.has('stop-mode'), true);

  fLocal.$('prompt').value = '改为方案 B';
  fLocal.scope.renderClaudeComposer(fLocal.task, action);
  assert.equal(action.dataset.mode, 'send');
  assert.equal(action.textContent, '发送');
  assert.equal(action.disabled, false);

  const fBoardQ = createFixture('claude', {status: 'running', needs_input: true}, {
    questionGroups: [{kind: 'claude', id: 'q1', questions: [{id: 'q0', question: '选哪个？'}]}],
  });
  const action2 = fBoardQ.$('send');
  fBoardQ.scope.renderClaudeComposer(fBoardQ.task, action2);
  assert.equal(action2.dataset.mode, 'interrupt');
  assert.equal(action2.textContent, '停止');
  assert.equal(action2.disabled, false);
});

test('stop_requested shows disabled 正在停止… initially, then enabled 强制结束 + stalled banner when stop_stalled is true', () => {
  for (const [provider, hostLabel] of [['antigravity', 'Antigravity'], ['claude', 'Claude']]) {
    const f = createFixture(provider, {status: 'running', stop_requested: true, stop_stalled: false});
    const action = f.$('send');

    f.scope.renderComposer(f.task);
    assert.equal(action.dataset.mode, 'interrupt');
    assert.equal(action.textContent, '正在停止…');
    assert.equal(action.disabled, true);
    assert.equal(f.$('followup-state').textContent, `已请求停止：${hostLabel} 桌面会话做完当前这一步就会停下。`);

    f.task.stop_stalled = true;
    f.scope.renderComposer(f.task);
    assert.equal(action.dataset.mode, 'force-stop');
    assert.equal(action.textContent, '强制结束');
    assert.equal(action.disabled, false);
    assert.equal(action.title, '桌面端当前步骤耗时过长或被弹窗阻塞，点击立即在看板结束本轮');
    assert.match(f.$('followup-state').textContent, /强制结束/);

    f.scope.interruptBusy = true;
    f.scope.renderClaudeComposer(f.task, action);
    assert.equal(action.dataset.mode, 'interrupt');
    assert.equal(action.disabled, true);
    assert.equal(action.textContent, '正在停止…');
    f.scope.interruptBusy = false;

    f.$('prompt').value = '下一条追问';
    f.scope.renderClaudeComposer(f.task, action);
    assert.equal(action.dataset.mode, 'send');
    assert.equal(action.textContent, '发送');
    assert.equal(action.disabled, false);
  }
});

test('submitting form in force-stop mode calls forceStopCurrent() with {turn_id, force: true}, updates notice, and refreshes', async () => {
  const f = createFixture('antigravity', {
    status: 'running',
    turn_id: 'inv-42',
    stop_requested: true,
    stop_stalled: true,
  }, {
    fetchHandler: async (url, opts = {}) => {
      f.requests.push({url, method: opts.method || 'GET', body: opts.body ? JSON.parse(opts.body) : null});
      return {
        ok: true,
        status: 200,
        text: async () => JSON.stringify({ok: true, status: 'stopped', notice: '已在看板结束当前轮次；可直接在下方发送新消息继续。'}),
      };
    },
    onRefresh: async (_scope, task) => {
      task.status = 'completed';
      task.stop_requested = false;
      task.stop_stalled = false;
    },
  });
  const action = f.$('send');
  f.scope.renderComposer(f.task);
  assert.equal(action.dataset.mode, 'force-stop');
  assert.equal(action.disabled, false);

  const submitListener = f.$('form').listeners.get('submit');
  assert.equal(typeof submitListener, 'function');
  submitListener({preventDefault() {}});
  await new Promise((resolve) => setTimeout(resolve, 20));

  assert.deepEqual(f.requests, [{
    url: '/api/sessions/session-stop-1/interrupt',
    method: 'POST',
    body: {turn_id: 'inv-42', force: true},
  }]);
  assert.equal(f.refreshCount(), 1);
  assert.equal(f.scope.interruptNotice, '已在看板结束当前轮次；可直接在下方发送新消息继续。');
  assert.equal(action.dataset.mode, 'send');
  assert.equal(action.textContent, '发送');
  assert.equal(action.disabled, false);
  assert.equal(f.$('followup-state').textContent, '已在看板结束当前轮次；可直接在下方发送新消息继续。');
});

test('idle solo and team composers stay in send mode during integrator deployments', () => {
  for (const team of [undefined, {enabled: true, status: 'completed'}]) {
    const callback = {batch_state: 'started', batch_seq: 7, state: 'armed', mode: team ? 'continue' : 'report'};
    const f = createFixture('codex', {
      status: 'completed', team, handoff_report_pending: true,
      ...(team ? {deploy_callback: callback} : {worktree: {deploy_callback: callback, deploy_running: true}}),
    });
    const action = f.$('send');
    f.scope.renderComposer(f.task);
    assert.equal(action.dataset.mode, 'send');
    assert.equal(action.textContent, '发送');
    assert.equal(action.disabled, false);
    assert.equal(f.$('prompt').placeholder,
      '主干第 7 批部署中 · 可直接追问，部署完成后仍会自动'+(team ? '唤醒继续' : '汇报结果')+'…');

    Object.assign(callback, {state: 'canceled', batch_seq: null, batch_state: 'deferred_waiting'});
    f.$('prompt').value = '目前进度如何？';
    f.scope.renderComposer(f.task);
    assert.equal(action.dataset.mode, 'send');
    assert.equal(action.disabled, false);
    assert.equal(f.$('prompt').placeholder, '主干部署中（已取消自动回调）· 可直接追问…');
  }
});
