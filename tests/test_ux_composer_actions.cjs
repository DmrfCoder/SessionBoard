'use strict';

const assert = require('node:assert/strict');
const {test} = require('node:test');
const vm = require('node:vm');
const {legacy} = require('./harness/frontend.cjs');

function deferred() {
  let resolve, reject;
  const promise = new Promise((ok, error) => { resolve = ok; reject = error; });
  return {promise, resolve, reject};
}

const response = (status, body) => ({ok: status < 400, status, text: async () => JSON.stringify(body)});
const tick = () => new Promise(resolve => setImmediate(resolve));

function element(tag) {
  const eventListeners = new Map();
  const node = {
    tagName: tag.toUpperCase(), children: [], dataset: {}, className: '', hidden: false,
    value: '', textContent: '', attributes: new Map(), disabled: false,
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; },
    setAttribute(key, value) { this.attributes.set(key, value); },
    removeAttribute(key) { this.attributes.delete(key); },
    addEventListener(event, listener) { eventListeners.set(event, listener); },
    removeEventListener(event, listener) {
      if (eventListeners.get(event) === listener) eventListeners.delete(event);
    },
    dispatchEvent(event) { return eventListeners.get(event.type)?.(event); },
    focus() { this.focused = true; },
    querySelectorAll() { return []; },
  };
  node.classList = {
    contains: key => node.className.split(' ').includes(key),
    toggle(key, active) {
      const classes = new Set(node.className.split(' ').filter(Boolean));
      if (active ?? !classes.has(key)) classes.add(key);
      else classes.delete(key);
      node.className = [...classes].join(' ');
    },
    add(key) { this.toggle(key, true); },
    remove(key) { this.toggle(key, false); },
  };
  return node;
}

function descendant(node, predicate) {
  if (predicate(node)) return node;
  for (const child of node.children || []) {
    const match = descendant(child, predicate);
    if (match) return match;
  }
  return null;
}

function view() {
  const elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, element('div'));
    return elements.get(id);
  };
  return {get, doc: {createElement: element, getElementById: get, addEventListener() {}, querySelectorAll: () => []}};
}

function legacyFixture(files) {
  const {get, doc} = view();
  const toasts = [];
  const requests = [];
  const ctx = {
    AbortController, Date, setTimeout, clearTimeout, boardBase: '', selected: 'A',
    selectionGeneration: 1, epoch: '0:mac1', deviceScope: 'pc:mac1:',
    busy: false, interruptBusy: false, interruptNotice: '',
    tasks: [{session_id: 'A', status: 'running', provider: 'claude', turn_id: 't1'}],
    followup: {status: 'running'}, queuedMessages: [], queuedEditingId: null,
    serverMessages: [], optimisticBySession: new Map(), confirmationBySession: new Map(),
    $: get, document: doc,
    hookQueuedProvider: () => true, selectedProvider: () => 'claude',
    activeComputerScope: () => ctx.deviceScope,
    currentComputerEpoch: () => ctx.epoch,
    isCurrentComputerEpoch: epoch => epoch === ctx.epoch,
    schedulePromptResize() {}, renderConversation() {}, showTask() {}, refresh() {},
    refreshQuestions() {}, refreshMessages() {},
    fetch(path, options = {}) {
      const req = {path, options, ...deferred()};
      requests.push(req);
      return req.promise;
    },
  };
  vm.createContext(ctx);
  vm.runInContext(legacy('api.js', ...files), ctx);
  ctx.Tatai.toast = {show: (message, tone) => toasts.push({message, tone})};
  return {ctx, get, toasts, requests};
}

function composerFixture() {
  const f = legacyFixture(['composer.js', 'outbox.js', 'followups.js', 'confirmation.js']);
  f.ctx.queuedMessages = [{request_id: 'q11', text: '第一条'}, {request_id: 'q22', text: '第二条'}];
  return f;
}

test('队列删除同帧消失，旧轮询无法恢复它，失败保留原顺序与气泡', async () => {
  const {ctx, requests, toasts} = composerFixture();
  const item = {requestId: 'q11', sessionId: 'A', state: 'queued', willQueue: true, text: '第一条'};
  ctx.optimisticItems('A').push(item);
  const action = ctx.deleteQueuedMessage('q11');
  assert.deepEqual(Array.from(ctx.currentQueuedItems(ctx.tasks[0]), row => row.request_id), ['q22']);
  assert.equal(ctx.optimisticItems('A').length, 0);
  const poll = ctx.refreshFollowup();
  requests[1].resolve(response(200, {queued_messages: ctx.queuedMessages, outbox: [{...item}]}));
  await poll;
  assert.equal(ctx.optimisticItems('A').length, 0);
  requests[0].resolve(response(503, {error: '电脑离线'}));
  await action;
  assert.deepEqual(Array.from(ctx.currentQueuedItems(ctx.tasks[0]), row => row.request_id), ['q11', 'q22']);
  assert.equal(ctx.optimisticItems('A')[0], item);
  assert.match(toasts[0].message, /电脑离线/);
});

test('队列编辑即时退出且其他行可操作，失败重新展开原输入', async () => {
  const {ctx, requests} = composerFixture();
  ctx.queuedEditingId = 'q11';
  const edit = ctx.saveEditedQueuedMessage('q11', '  改好的草稿  ');
  assert.equal(ctx.queuedEditingId, null);
  assert.equal(ctx.currentQueuedItems(ctx.tasks[0])[0].text, '改好的草稿');
  const remove = ctx.deleteQueuedMessage('q22');
  assert.equal(requests.length, 2);
  requests[0].resolve(response(409, {error: '暂时无法编辑'}));
  await edit;
  assert.equal(ctx.queuedEditingId, 'q11');
  assert.equal(vm.runInContext('queuedEditDraft', ctx), '  改好的草稿  ');
  assert.equal(ctx.currentQueuedItems(ctx.tasks[0])[0].text, '第一条');
  requests[1].resolve(response(200, {}));
  await remove;
  requests[2].resolve(response(200, {queued_messages: [{request_id: 'q22', text: '旧轮询'}]}));
  await tick();
  assert.equal(ctx.currentQueuedItems(ctx.tasks[0]).some(row => row.request_id === 'q22'), false);
});

test('直接追问期间保留停止操作并拦截重复发送，409 后保留原队列', async () => {
  const {ctx, get, requests, toasts} = composerFixture();
  const task = ctx.tasks[0];
  task.provider = 'codex';
  task.supports_mid_turn_followup = true;
  ctx.showTask = () => {
    ctx.renderQueuedPanel(task);
    ctx.renderClaudeComposer(task, get('send'));
  };

  const action = ctx.sendQueuedMessageNow('q22');
  assert.equal(get('send').textContent, '停止');
  assert.equal(get('send').dataset.mode, 'interrupt');
  assert.equal(get('send').disabled, false);
  assert.equal(get('queued-sub').textContent, '正在直接发送追问…');
  const sendingRow = descendant(get('queued-list'), node => node.dataset.requestId === 'q22');
  const sendingButton = descendant(sendingRow, node => node.dataset.queuedAct === 'send-now');
  assert.equal(sendingButton.title, '正在直接发送追问…');
  assert.equal(sendingButton.disabled, true);
  await ctx.sendQueuedMessageNow('q11');
  assert.equal(requests.length, 1);
  assert.equal(requests[0].path, '/api/sessions/A/followup');
  assert.equal(requests[0].options.method, 'POST');
  assert.deepEqual(JSON.parse(requests[0].options.body), {send_now: 'q22'});

  requests[0].resolve(response(409, {error: '当前会话无法直接追问'}));
  await action;
  assert.equal(requests.length, 1);
  assert.equal(get('send').textContent, '停止');
  assert.equal(get('queued-sub').textContent, '本轮结束后自动发送 · 可点右侧直接追问');
  assert.deepEqual(Array.from(ctx.currentQueuedItems(task), row => row.request_id), ['q11', 'q22']);
  assert.match(toasts[0].message, /当前会话无法直接追问/);
});

test('移除 Outbox 同帧隐藏并挡住本机旧快照，另一设备的同 ID 不受影响', async () => {
  const {ctx, requests, toasts} = composerFixture();
  const item = {requestId: 'old', sessionId: 'A', state: 'failed', fromServer: true};
  ctx.optimisticItems('A').push(item);
  const dismiss = ctx.dismissOutbox(item);
  ctx.reconcileOutbox('A', [item]);
  assert.equal(ctx.optimisticItems('A').length, 0);
  requests[0].reject(Error('离线'));
  await dismiss;
  assert.equal(ctx.optimisticItems('A')[0], item);
  assert.match(toasts[0].message, /离线/);
  const retry = ctx.dismissOutbox(item);
  requests[1].resolve(response(200, {}));
  await retry;
  requests[2].resolve(response(200, {outbox: [item]}));
  await tick();
  assert.equal(ctx.optimisticItems('A').length, 0);
  ctx.deviceScope = 'pc:mac2:';
  ctx.reconcileOutbox('A', [item]);
  assert.equal(ctx.optimisticItems('A').length, 1);
});

for (const [method, path, payload, current] of [
  ['refreshFollowup', 'followup', value => ({followup: {notice: value}}), ctx => ctx.followup?.notice],
  ['refreshConfirmation', 'confirmation', value => ({enabled: true, marker: value}), ctx => ctx.confirmationBySession.get('A')?.marker],
]) {
  test(method + ' 会取消 A→B→A 的旧读，即使旧响应忽略中止仍不会写入', async () => {
    const {ctx, requests} = composerFixture();
    const old = ctx[method]();
    assert.equal(ctx[method](), old, '同一次选中的轮询复用在途请求');
    ctx.selected = 'B';
    ctx.selectionGeneration++;
    const middle = ctx[method]();
    assert.equal(requests[0].options.signal.aborted, true);
    ctx.selected = 'A';
    ctx.selectionGeneration++;
    const latest = ctx[method]();
    assert.equal(requests[1].options.signal.aborted, true);
    assert.equal(requests[2].path, '/api/sessions/A/' + path);
    requests[2].resolve(response(200, payload('新')));
    await latest;
    requests[1].resolve(response(200, payload('中')));
    requests[0].resolve(response(200, payload('旧')));
    await Promise.all([old, middle]);
    assert.equal(current(ctx), '新');
  });
}

test('新建会话各入口默认选中多 Agent 协同模式，显式指定宿主仍生效', () => {
  const fs = require('node:fs');
  const path = require('node:path');
  const html = fs.readFileSync(path.join(__dirname, '..', 'assets', 'dashboard.html'), 'utf8');
  assert.match(html, /data-host="team"[^>]*aria-pressed="true"/);
  assert.match(html, /data-host="codex"[^>]*aria-pressed="false"/);

  const {ctx, get} = legacyFixture(['new-task-bindings.js', 'new-task.js', 'draft.js']);
  ctx.document.body = element('body');
  Object.assign(ctx, {
    Event, Option: function Option(text, value) { Object.assign(this, {text, value}); },
    newTaskWorktree: null, folderView: null,
    disposeWorktreeChoice() {}, updateWorktreeChoice() {}, worktreeEpoch: () => ctx.epoch,
    saveListScroll() {}, select() {}, showTask() {}, schedulePromptResize() {},
    promptDrafts: {load: () => '', save() {}},
    renderDraftIntro() {}, renderDraftComposer() {},
    crypto: {randomUUID: () => '11111111-2222-4333-8444-555555555555'},
  });
  assert.equal(vm.runInContext('newTaskHost', ctx), 'team');

  // 即使之前改选了 codex，无参重新打开新建弹窗也会默认回到 team
  vm.runInContext("newTaskHost = 'codex'", ctx);
  ctx.openNewTask();
  assert.equal(vm.runInContext('newTaskHost', ctx), 'team');
  assert.match(get('new-task-note').textContent, /多 Agent 跨宿主协同模式/);

  // 显式指定 preset.host 时仍尊重指定宿主
  ctx.openNewTask({host: 'claude'});
  assert.equal(vm.runInContext('newTaskHost', ctx), 'claude');

  // startDraft 未指定 host 时默认 team；显式指定 codex 时保留 codex
  ctx.startDraft({root: '/work/demo', name: 'Demo'});
  assert.equal(vm.runInContext('draft.host', ctx), 'team');
  ctx.startDraft({host: 'codex', root: '/work/demo', name: 'Demo'});
  assert.equal(vm.runInContext('draft.host', ctx), 'codex');
});

test('新建弹窗冷启动可选纯聊天，换宿主取消旧 GET，重开即时复用项目', async () => {
  const {ctx, get, requests} = legacyFixture(['new-task.js']);
  Object.assign(ctx, {
    Event, Option: function Option(text, value) { Object.assign(this, {text, value}); },
    newTaskHost: 'codex', newTaskRoot: '', newTaskProjects: [], newTaskWorktree: null, folderView: null,
    disposeWorktreeChoice() {}, updateWorktreeChoice() {}, worktreeEpoch: () => ctx.epoch,
  });
  ctx.openNewTask();
  assert.equal(get('new-task-modal').hidden, false);
  assert.equal(get('project-select').value, '__chat__');
  assert.equal(get('create-new-task').disabled, false);
  ctx.newTaskHost = 'claude';
  const loaded = ctx.loadNewTaskProjects();
  assert.equal(requests[0].options.signal.aborted, true);
  assert.equal(requests[1].path, '/api/projects?host=claude');
  requests[1].resolve(response(200, {projects: [{projectId: 'work-claude'}]}));
  await loaded;
  assert.equal(get('project-select').value, '__chat__');
  requests[0].resolve(response(200, {projects: [{projectId: 'late-codex'}]}));
  await tick();
  ctx.openNewTask({host: 'claude'});
  assert.equal(get('project-select').value, 'work-claude');
  assert.equal(get('create-new-task').disabled, false);
  requests[2].resolve(response(503, {}));
  await tick();
  assert.equal(get('project-select').value, 'work-claude');
});

test('修改需求立即回填与聚焦，取消请求失败后重新展示确认栏并保留草稿', async () => {
  const {ctx, get, requests, toasts} = composerFixture();
  ctx.followup = {confirmation_pending: true, client_request_id: 'turn', original_prompt: '旧需求'};
  get('prompt').value = '已写的补充';
  const action = ctx.resolveConfirmation('cancel', {edit: true});
  assert.equal(ctx.confirmationPendingForComposer(), false);
  assert.equal(get('prompt').value, '旧需求\n\n已写的补充');
  assert.equal(get('prompt').focused, true);
  requests[0].reject(Error('连接中断'));
  assert.equal(await action, false);
  assert.equal(ctx.confirmationPendingForComposer(), true);
  assert.equal(get('prompt').value, '旧需求\n\n已写的补充');
  assert.match(toasts[0].message, /连接中断/);
});

test('权限档位即时更新并收起面板，旧任务快照不使档位回弹，403 回滚', async () => {
  const {createPermissionUI} = await import('../web/src/approvals/permissions-ui.js');
  const {get, doc} = view();
  const job = deferred();
  const ui = createPermissionUI({doc, onSelectTier: () => job.promise});
  const task = {session_id: 'A', provider: 'codex', origin: 'cli', permission_tier: 'ask'};
  const pill = get('permission-pill'), panel = get('permission-panel');
  ui.renderSession(task);
  pill.dispatchEvent({type: 'click'});
  const next = descendant(panel, node => node.tagName === 'BUTTON' && node.dataset.tier === 'auto_edit');
  assert.ok(next);
  next.dispatchEvent({type: 'click'});
  assert.equal(pill.dataset.tier, 'auto_edit');
  assert.equal(panel.hidden, true);
  ui.renderSession(task);
  assert.equal(pill.dataset.tier, 'auto_edit');
  job.resolve({status: 403, error: 'remote_cap_exceeded'});
  await tick();
  assert.equal(pill.dataset.tier, 'ask');
  assert.equal(panel.hidden, false);
  assert.match(descendant(panel, node => node.className === 'permission-error').textContent, /远程权限上限/);
});

test('审批提交缩成同步态，失败保留拒因，已决后旧轮询不会恢复操作按钮', async () => {
  const {createApprovals} = await import('../web/src/approvals/index.js');
  const {get, doc} = view();
  const ticket = {
    id: 'ticket', session_id: 'A', state: 'pending', title: '执行命令',
    actions: ['deny_with_message'], detail: {command: 'pwd'},
  };
  let decision = deferred();
  const ctrl = createApprovals({document: doc, net: {request: async (path, options) => {
    if (options.method === 'POST') return decision.promise;
    return path.includes('?') ? response(200, {approvals: [ticket]}) : response(200, ticket);
  }}});
  await ctrl.selectSession('A');
  const stream = get('approval-stream');
  const openDeny = descendant(stream, node => node.dataset.decision === 'deny_with_message');
  openDeny.dispatchEvent({type: 'click'});
  const input = descendant(stream, node => node.tagName === 'TEXTAREA');
  input.value = '请先补齐验证';
  input.dispatchEvent({type: 'input'});
  const sending = ctrl.decideTicket('ticket', 'deny_with_message', input.value);
  assert.equal(stream.children[0].textContent, '提交中…');
  assert.equal(descendant(stream, node => node.dataset.decision === 'deny_with_message'), null);
  decision.resolve(response(403, {message: '需要机主处理'}));
  await sending;
  await tick();
  assert.equal(descendant(stream, node => node.tagName === 'TEXTAREA').value, '请先补齐验证');
  decision = deferred();
  const retry = ctrl.decideTicket('ticket', 'deny_with_message', input.value);
  decision.resolve(response(200, {ticket: {...ticket, state: 'denied', actions: []}, delivered: true}));
  await retry;
  await ctrl.refreshSessionApprovals('A', {force: true});
  assert.equal(ctrl.hasPendingTickets('A'), false);
  assert.equal(ctrl.getSessionTickets('A')[0].state, 'denied');
  ctrl.dispose();
});

test('问题提交立即折叠，网络不确定恢复同一份答案并复用请求 ID', async () => {
  const {ctx, get, requests} = legacyFixture(['questions.js']);
  Object.assign(ctx, {
    questionGroups: [{id: 'g1', turn_id: 't1', questions: [{id: 'q0', question: '如何继续？', options: ['继续']}]}],
    questionConnected: true, questionSignature: '', questionDrafts: new Map(), questionSends: new Map(),
    renderComposer() {}, newRequestId: () => 'req-' + (requests.length + 1),
  });
  ctx.renderQuestions();
  const forms = get('question-forms'), panel = get('question-panel');
  const input = descendant(forms, node => node.tagName === 'TEXTAREA');
  input.value = '补充原答案';
  input.dispatchEvent({type: 'input'});
  const submitAnswer = () => forms.children[0].dispatchEvent({type: 'submit', preventDefault() {}});
  const first = submitAnswer();
  assert.equal(panel.hidden, true);
  assert.equal(ctx.isQuestionAnsweredLocally('A', 'g1'), true);
  requests[0].reject(Error('网络断开'));
  await first;
  assert.equal(panel.hidden, false);
  assert.equal(descendant(forms, node => node.tagName === 'TEXTAREA').value, '补充原答案');
  assert.equal(descendant(forms, node => node.type === 'submit').disabled, false);
  const second = submitAnswer();
  assert.deepEqual(JSON.parse(requests[0].options.body), JSON.parse(requests[1].options.body));
  requests[1].resolve(response(200, {resolved: true}));
  await second;
  assert.equal(panel.hidden, true);
});

test('追问立即进入轻发送态，A 会话的 POST 与后续 GET 均可和 B 会话提交独立进行', async () => {
  const {ctx, get, requests} = composerFixture();
  ctx.tasks.push({session_id: 'B', status: 'completed', provider: 'claude'});
  Object.assign(ctx, {chosenModel: '', chosenEffort: '', settingsSignature: ''});
  const firstItem = {sessionId: 'A', requestId: 'm1', state: 'pending', text: '第一条'};
  const nextItem = {sessionId: 'B', requestId: 'm2', state: 'pending', text: '第二条'};
  ctx.optimisticItems('A').push(firstItem);
  ctx.optimisticItems('B').push(nextItem);
  const first = ctx.sendFollowup(firstItem);
  assert.match(ctx.optimisticNode(firstItem).className, /is-optimistic-pending/);
  get('prompt').value = '下一条消息';
  ctx.renderClaudeComposer(ctx.tasks[0], get('send'));
  assert.equal(get('send').classList.contains('is-action-busy'), true);
  ctx.selected = 'B';
  ctx.selectionGeneration++;
  const next = ctx.sendFollowup(nextItem);
  await tick();
  assert.equal(requests[1].path, '/api/sessions/B/followup');
  requests[0].resolve(response(200, {queued: true}));
  await first;
  assert.equal(ctx.isFollowupSubmitting('B'), true);
  requests[1].resolve(response(200, {queued: false}));
  await next;
  assert.equal(ctx.isFollowupSubmitting('B'), false, '慢 GET 不持有发送锁');
  requests[2].resolve(response(200, {followup: {status: 'running'}}));
  await tick();
});

test('TRAE 点击和回车追问、202 回执、失败重试及只读访客守卫', async () => {
  const {ctx, get, requests} = composerFixture();
  const task = {session_id: 'A', status: 'completed', provider: 'trae'};
  let nextId = 0;
  Object.assign(ctx, {
    tasks: [task], followup: null, draft: null, quote: null, pendingPhotos: [],
    hookQueuedProvider: () => false, selectedProvider: () => 'trae',
    newRequestId: () => 'trae-req-' + (++nextId),
    hostIcon: () => element('span'), providerName: () => 'TRAE',
    currentApprovalAttempt: () => null, questionGroups: [],
    renderSettings() {}, renderAntigravityTransportControl() {}, syncSettingChips() {}, localBoard: () => true,
    modelCatalog: [], chosenModel: '', chosenEffort: '', settingsSignature: '',
    promptDrafts: {save() {}}, renderPendingPhotos() {},
    conversationScroller: {latest() {}}, conversationIsRunning: () => false,
    window: {}, addEventListener() {},
    showTask: () => ctx.renderComposer(task),
  });
  ctx.document.createTextNode = textContent => ({textContent});
  vm.runInContext(legacy('composer-bindings.js', 'viewport-bindings.js'), ctx);
  const send = get('send'), prompt = get('prompt');
  const submit = () => get('form').dispatchEvent({type: 'submit', preventDefault() {}});
  const enter = () => prompt.dispatchEvent({type: 'keydown', key: 'Enter', preventDefault() {}});
  get('form').requestSubmit = submit;

  ctx.showTask();
  // Exercise the request boundary even if the composer retained stale settings.
  ctx.chosenModel = 'stale-model';
  ctx.chosenEffort = 'high';
  prompt.value = '继续检查';
  submit();
  assert.equal(send.disabled, true);
  assert.equal(send.textContent, '发送中…');
  assert.equal(send.attributes.get('aria-busy'), 'true');
  prompt.value = '等待时保留的草稿';
  enter();
  await tick();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].path, '/api/sessions/A/followup');
  assert.equal(requests[0].options.method, 'POST');
  assert.deepEqual(JSON.parse(requests[0].options.body), {
    prompt: '继续检查', image_ids: [], client_request_id: 'trae-req-1',
  });
  const row = {requestId: 'trae-req-1', text: '继续检查', state: 'queued'};
  requests[0].resolve(response(202, {followup: {status: 'waiting_session'}, outbox: [row]}));
  await tick();
  assert.equal(ctx.isFollowupSubmitting('A'), false);
  assert.equal(send.disabled, true);
  assert.match(get('followup-state').textContent, /等待投递到 TRAE 原对话/);
  assert.equal(ctx.optimisticItems('A')[0].state, 'queued');
  enter();
  assert.equal(requests.length, 1);
  assert.equal(prompt.value, '等待时保留的草稿');

  const poll = ctx.refreshFollowup();
  requests[1].resolve(response(200, {
    followup: {status: 'failed', error: '投递失败', client_request_id: row.requestId},
    outbox: [{...row, state: 'failed', error: '投递失败'}],
  }));
  await poll;
  assert.equal(send.disabled, false);
  assert.equal(get('followup-state').textContent, '投递失败');
  const retry = descendant(ctx.optimisticNode(ctx.optimisticItems('A')[0]), node => node.className === 'retry-button');
  const retrying = retry.dispatchEvent({type: 'click'});
  await tick();
  assert.equal(JSON.parse(requests[2].options.body).retry_of, row.requestId);
  ctx.serverMessages = [{role: 'user', text: row.text, request_id: 'trae-req-2'}];
  requests[2].resolve(response(202, {
    followup: {status: 'completed'},
    outbox: [{...row, requestId: 'trae-req-2', state: 'delivered'}],
  }));
  await retrying;
  assert.equal(ctx.optimisticItems('A').length, 0);

  enter();
  await tick();
  assert.equal(JSON.parse(requests[3].options.body).prompt, '等待时保留的草稿');
  requests[3].resolve(response(400, {error: '提交失败'}));
  await tick();
  assert.equal(send.disabled, false);

  ctx.isShareGuest = () => true;
  ctx.shareGuestInfo = () => ({mode: 'view'});
  ctx.showTask();
  assert.equal(get('composer-card').hidden, true);
  assert.equal(get('share-readonly-footer').hidden, false);
  prompt.value = '只读访客的草稿';
  submit();
  enter();
  await ctx.sendFollowup(ctx.optimisticItems('A')[0]);
  assert.equal(requests.length, 4);
  assert.equal(prompt.value, '只读访客的草稿');
});

test('TRAE 停止按钮直接重置看板状态，无需宿主轮次 ID', async () => {
  const {ctx, get, requests} = composerFixture();
  ctx.tasks = [{session_id: 'A', status: 'running', provider: 'trae'}];
  ctx.followup = null;
  ctx.hookQueuedProvider = () => false;
  const stop = ctx.interruptCurrent();
  assert.equal(requests[0].path, '/api/sessions/A/interrupt');
  assert.equal(requests[0].options.method, 'POST');
  assert.deepEqual(JSON.parse(requests[0].options.body), {});
  requests[0].resolve(response(200, {status: 'completed', notice: '已重置看板状态'}));
  await stop;
  assert.equal(ctx.interruptNotice, '已重置看板状态');
});

test('停止后本地状态立即进入等待，取消及强制结束各有独立进度文案', async () => {
  const {ctx, get, requests} = composerFixture();
  const background = deferred();
  ctx.refresh = () => background.promise;
  const task = ctx.tasks[0], button = get('send');
  const stop = ctx.interruptCurrent();
  ctx.renderClaudeComposer(task, button);
  assert.equal(button.textContent, '正在停止…');
  requests[0].resolve(response(202, {status: 'stopping'}));
  await stop;
  ctx.renderClaudeComposer(task, button);
  assert.equal(button.disabled, true);
  const cancel = ctx.cancelStopRequest();
  ctx.renderClaudeComposer(task, button);
  assert.equal(button.textContent, '正在取消停止…');
  requests[1].resolve(response(200, {canceled: true}));
  await cancel;
  ctx.renderClaudeComposer(task, button);
  assert.equal(button.textContent, '停止');
  const force = ctx.forceStopCurrent();
  ctx.renderClaudeComposer(task, button);
  assert.equal(button.textContent, '正在强制结束…');
  requests[2].resolve(response(200, {status: 'stopped'}));
  await force;
  ctx.renderClaudeComposer(task, button);
  assert.equal(button.dataset.mode, 'send');
  background.resolve();
});

test('旧审批票据已提交时抵抗旧轮询，不影响下一张票据', async () => {
  const {ctx, requests} = legacyFixture(['approval.js', 'followups.js', 'outbox.js']);
  const old = {status: 'needs_approval', approval: {ticket: 'old'}};
  ctx.followup = old;
  const first = ctx.decide('accept');
  assert.equal(ctx.currentApprovalAttempt().busy, 'accept');
  requests[0].resolve(response(200, {ok: true}));
  await first;
  requests[1].resolve(response(200, {followup: old}));
  await tick();
  assert.equal(ctx.currentApprovalAttempt().resolved, true);
  await ctx.decide('decline');
  assert.equal(requests.length, 2);
  ctx.followup = {status: 'needs_approval', approval: {ticket: 'new'}};
  const next = ctx.decide('decline');
  assert.equal(ctx.currentApprovalAttempt().busy, 'decline');
  requests[2].resolve(response(403, {error: '无法处理'}));
  await next;
  assert.equal(ctx.currentApprovalAttempt().busy, null);
  assert.match(ctx.currentApprovalAttempt().error, /无法处理/);
});
