'use strict';

const assert = require('node:assert/strict');
const {randomUUID} = require('node:crypto');
const {test} = require('node:test');
const vm = require('node:vm');
const {legacy, page} = require('./harness/frontend.cjs');

const id = n => '11111111-1111-4111-8111-' + String(n).padStart(12, '0');
const current = id(1), alpha = id(2), beta = id(3), gamma = id(4), delta = id(5);
const integrator = id(6), creating = id(7), remote = id(8), created = id(9);
const root = '/test/project';
const noop = () => {};
const plain = value => JSON.parse(JSON.stringify(value));
const tick = () => new Promise(setImmediate);
const reply = (data, status = 200) => ({ok: status < 400, status, text: async () => JSON.stringify(data)});

function element(tag = 'div') {
  const listeners = new Map(), attrs = new Map();
  const node = {
    tagName: tag.toUpperCase(), children: [], dataset: {}, className: '',
    textContent: '', value: '', disabled: false, hidden: true,
    append(...children) {this.children.push(...children);},
    prepend(...children) {this.children.unshift(...children);},
    replaceChildren(...children) {this.children = children;},
    querySelector(selector) {return selectAll(this, selector.slice(1))[0] || null;},
    setAttribute(name, value) {attrs.set(name, String(value));},
    getAttribute(name) {return attrs.get(name) ?? null;},
    addEventListener(type, listener) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(listener);
    },
    dispatch(type, props) {
      const event = {target: this, preventDefault() {this.prevented = true;}, ...props};
      for (const fn of listeners.get(type) || []) fn(event);
      return event;
    },
    setSelectionRange(start, end) {this.selectionStart = start; this.selectionEnd = end;},
    focus() {this.focused = true;},
  };
  node.classList = {
    contains(name) {return node.className.split(' ').includes(name);},
    toggle(name, enabled) {
      const classes = new Set(node.className.split(' ').filter(Boolean));
      if (enabled ?? !classes.has(name)) classes.add(name);
      else classes.delete(name);
      node.className = [...classes].join(' ');
    },
    add(name) {this.toggle(name, true);},
    remove(name) {this.toggle(name, false);},
  };
  return node;
}

function selectAll(node, className) {
  return (node.children || []).flatMap(child => [
    ...(child.classList?.contains(className) ? [child] : []),
    ...selectAll(child, className),
  ]);
}

function makeStorage() {
  const map = new Map();
  return {
    getItem: key => map.get(key) ?? null,
    setItem: (key, value) => map.set(key, value),
    removeItem: key => map.delete(key),
  };
}

function fixture({storage = makeStorage(), guest = false, device = 'pc:a:', respond = req => {
  if (req.path === '/api/threads') return reply({threadId: created});
  if (req.path.startsWith('/api/sessions/search?')) return reply({matches: []});
  return reply({followup: {status: 'starting'}});
}} = {}) {
  const elements = new Map(), timers = new Map(), requests = [], toasts = [], navigations = [];
  let timerId = 0;
  const get = key => {
    if (!elements.has(key)) elements.set(key, element());
    return elements.get(key);
  };
  const tasks = [
    {session_id: current, title: '当前', provider: 'codex', status: 'completed', last_activity_at: 100},
    {session_id: alpha, title: 'Alpha 会话', project_name: 'Alpha 项目', provider: 'claude', last_activity_at: 20},
    {session_id: beta, auto_title: 'Beta', provider: 'codex', last_activity_at: 40},
    {session_id: gamma, custom_title: 'Gamma', provider: 'antigravity', last_activity_at: 30},
    {session_id: delta, title: 'Delta', last_activity_at: 10},
    {session_id: integrator, title: '内部发布', is_repo_integrator: true, last_activity_at: 90},
    {session_id: creating, title: '临时创建', is_draft_creating: true, last_activity_at: 80},
  ];
  const ctx = vm.createContext({
    $: get, window: {}, location: {pathname: '/', search: ''}, boardBase: '',
    boardPath: path => path, history: {replaceState: noop, state: null}, URLSearchParams, URL,
    document: {createElement: element, createTextNode: textContent => ({textContent}), body: element('body'),
      addEventListener: noop, querySelectorAll: () => []},
    localStorage: storage, AbortController, crypto: {randomUUID}, newRequestId: randomUUID,
    setTimeout(fn, ms) {timers.set(++timerId, {fn, ms}); return timerId;},
    clearTimeout: timer => timers.delete(timer),
    addEventListener: noop, requestAnimationFrame: noop, cancelAnimationFrame: noop,
    isMobileLayout: () => false, isListVisible: () => true, saveListScroll: noop,
    closeTransientOverlays: noop, schedulePromptResize: noop,
    hostIcon: host => Object.assign(element('span'), {className: 'host-icon', textContent: host}),
    providerName: host => host, renderMarkdown: (node, content) => {node.textContent = content;},
    empty: textContent => ({textContent}), idPattern: /^[0-9a-f-]{36}$/,
    dateTime: new Intl.DateTimeFormat('zh-CN'),
    draft: null, selected: current, tasks, pendingPhotos: [], serverMessages: [], queuedMessages: [],
    messages: get('messages'), list: get('list'), busy: false, followup: null, quote: null,
    chosenModel: '', chosenEffort: '', settingsSignature: '', finalOnlyKey: 'final:', selectionGeneration: 0,
    messagesAbort: null, listScrollFrame: 0, savedListScrollTop: 0, optimisticBySession: new Map(), messageNodes: new Map(),
    conversationScroller: {reset: noop, latest: noop, afterRender: noop},
    activeComputerScope: () => ctx.activeComputerScope.draftOverride ?? device,
    isShareGuest: () => guest,
    hookQueuedProvider: () => false, conversationIsRunning: task => task?.status === 'running',
    showCachedConversation: noop, refreshMessages: noop, refreshQuestions: noop, refreshConfirmation: noop,
    renderQuestions: noop, renderConversation: noop, refresh: noop, renderList: noop,
    renderPendingPhotos: noop, switchPendingPhotos: () => {ctx.pendingPhotos = [];},
    showTask: () => ctx.draft ? ctx.renderDraft() : ctx.renderSessionRefBar(),
    antigravityUsesCli: () => false, renderAntigravityTransportControl: noop,
    syncSettingChips: noop, awaitNewSession: async () => {},
    async fetch(path, options = {}) {
      const request = {path, body: options.body ? JSON.parse(options.body) : null, signal: options.signal};
      requests.push(request);
      return respond(request);
    },
    Tatai: {toast: {show: message => toasts.push(message)}},
  });
  vm.runInContext(legacy('api.js','prompt-drafts.js','session-refs.js','teams.js','composer.js','messages.js',
    'outbox.js','followups.js','composer-bindings.js','viewport-bindings.js','draft.js','draft-composer.js','navigation.js'), ctx);
  ctx.promptDrafts = ctx.createDraftStore(storage, 'codex-session-board-draft:');
  ctx.renderClaudeComposer = noop;
  ctx.loadTeamCatalog = noop;
  ctx.refreshFollowup = noop;
  const navigate = ctx.navigateToTask;
  ctx.navigateToTask = (sid, read) => {navigations.push([sid, read]); navigate(sid, read);};
  ctx.renderSessionRefBar();
  return {
    ctx, get, tasks, requests, toasts, navigations,
    popup: () => vm.runInContext('teamMentionPopoverElements', ctx),
    options() {return selectAll(this.popup().list, 'team-mention-option');},
    input(value) {
      const prompt = get('prompt');
      prompt.value = value;
      prompt.setSelectionRange(value.length, value.length);
      prompt.dispatch('input');
    },
    async debounce() {
      for (const [key, {fn, ms}] of [...timers]) {
        if (ms === 180) {timers.delete(key); void fn();}
      }
      await tick();
    },
    refs: () => Array.from(ctx.getActiveSessionRefs(), ref => ref.session_id),
    setGuest(value) {guest = value; ctx.renderSessionRefBar();},
    setDevice(value) {ctx.closeTeamMentionPopover(); device = value; ctx.renderSessionRefBar();},
  };
}

test('单模型输入全角 @ 后按键选会话，快捷按钮也能筛选、去重和移除', async () => {
  assert.match(page(), /id="quote-preview"[^\n]*\n\s*<div class="session-ref-bar" id="session-ref-bar"/);
  const h = fixture();
  h.input('参考＠Alpha');
  assert.equal(h.popup().pop.hidden, false);
  assert.equal(h.options().length, 1);
  assert.equal(h.options()[0].getAttribute('aria-selected'), 'true');
  assert.equal(h.get('prompt').dispatch('keydown', {key: 'Enter'}).prevented, true);
  assert.equal(h.get('prompt').value, '参考');
  assert.deepEqual(h.refs(), [alpha]);
  assert.equal(h.get('session-ref-bar').hidden, false);
  assert.equal(h.get('prompt').focused, true);

  h.get('session-ref-picker').dispatch('click');
  assert.equal(h.popup().search.focused, true);
  assert.equal(h.popup().search.hidden, false);
  assert.equal(h.options().length, 3, '排除当前会话、集成器、临时行、已选项');
  h.popup().search.value = 'Gamma';
  h.popup().search.dispatch('input');
  assert.equal(h.options().length, 1);
  h.options()[0].dispatch('click');
  assert.deepEqual(h.refs(), [alpha, gamma]);
  assert.equal(h.ctx.addSessionRef(h.tasks[2]), true);
  assert.equal(h.ctx.addSessionRef(h.tasks[4]), false);
  assert.match(h.toasts.at(-1), /最多引用 3 个会话/);
  assert.equal(h.ctx.addSessionRef(h.tasks[1]), false);
  assert.equal(h.ctx.addSessionRef(h.tasks[0]), false);
  assert.equal(h.ctx.addSessionRef(h.tasks[5]), false);
  h.get('session-ref-bar').querySelector('.session-ref-remove').dispatch('click');
  assert.deepEqual(h.refs(), [gamma, beta]);
  await h.debounce();
  assert.equal(h.requests.length, 0, '选中后取消尚未发出的搜索');
});

test('编队角色与会话分组可跨组键盘选择，并保留原角色插入', () => {
  const h = fixture();
  h.tasks[0].team = {enabled: true, roles: [{id: '2-1', mention: '2-1', name: '开发', host: 'codex'}]};
  h.input('任务 @');
  assert.deepEqual(selectAll(h.popup().list, 'team-mention-popover-head').map(x => x.textContent), ['协同角色','引用其他会话']);
  h.get('prompt').dispatch('keydown', {key: 'ArrowDown'});
  assert.equal(h.options()[1].getAttribute('aria-selected'), 'true');
  h.get('prompt').dispatch('keydown', {key: 'Enter'});
  assert.deepEqual(h.refs(), [beta], '首个会话按活跃时间排序');
  assert.equal(h.get('prompt').value, '任务 ');
  h.input('请 @2-');
  h.get('prompt').dispatch('keydown', {key: 'Tab'});
  assert.equal(h.get('prompt').value, '请 @2-1 ');
  h.input('新 @');
  h.get('prompt').dispatch('keydown', {key: 'Escape'});
  assert.equal(h.popup().pop.hidden, true);
  assert.equal(h.get('prompt').value, '新 @');
});

test('远端搜索防抖、排除重复条目，旧响应无法覆盖新输入', async () => {
  const pending = [];
  const h = fixture({respond: req => new Promise(resolve => pending.push({req, resolve}))});
  h.input('@Al');
  h.input('@Alp');
  assert.equal(h.requests.length, 0);
  await h.debounce();
  assert.deepEqual(h.requests.map(x => x.path), ['/api/sessions/search?q=Alp&limit=8']);
  h.input('@Beta');
  assert.equal(h.requests[0].signal.aborted, true);
  await h.debounce();
  assert.equal(h.requests[1].path, '/api/sessions/search?q=Beta&limit=8');
  pending[1].resolve(reply({matches: [
    {session_id: beta, snippet: '重复'}, {session_id: remote, snippet: '远端正文命中'}, {session_id: integrator},
  ]}));
  await tick();
  assert.equal(h.options().length, 2);
  assert.equal(h.options()[1].querySelector('.team-mention-option-meta').textContent, '远端正文命中');
  pending[0].resolve(reply({matches: [{session_id: alpha}]}));
  await tick();
  assert.equal(h.options().length, 2);
  h.options()[1].dispatch('click');
  assert.deepEqual(h.refs(), [remote]);
});

test('新建草稿引用按电脑和项目持久化，失败可继续编辑，成功与丢弃会清空草稿引用', async () => {
  const storage = makeStorage();
  let attempts = 0;
  const h = fixture({storage, respond: () => ++attempts === 1 ? reply({error: '创建失败'}, 503) : reply({threadId: created})});
  h.ctx.navigateToDraft({root, name: '测试项目', host: 'codex'});
  h.input('@Alpha');
  h.options()[0].dispatch('click');
  assert.deepEqual(h.refs(), [alpha]);
  assert.equal(h.get('draft-dock').querySelector('.draft-dock-preview').textContent, '引用会话 (1)');
  const draftId = h.ctx.draft.id;
  h.ctx.navigateToTask(current);
  assert.deepEqual(h.refs(), []);
  h.setDevice('pc:b:');
  h.ctx.startDraft({root, name: '另一电脑', host: 'codex'});
  assert.deepEqual(h.refs(), []);
  h.ctx.select(null);
  h.setDevice('pc:a:');
  h.ctx.navigateToSavedDraft(draftId);
  assert.deepEqual(h.refs(), [alpha]);
  const restored = fixture({storage});
  restored.ctx.startDraft({root, host: 'codex'});
  assert.deepEqual(restored.refs(), [alpha]);

  h.input('读取引用会话');
  const failed = h.ctx.sendDraft();
  assert.ok(h.get('messages').querySelector('.session-ref-chips'));
  await failed;
  assert.deepEqual(h.requests[0].body.referenced_sessions, [{session_id: alpha}]);
  assert.deepEqual(h.refs(), [alpha]);
  assert.equal(h.get('session-ref-bar').hidden, false);
  await h.ctx.sendDraft();
  assert.deepEqual(h.requests[1].body.referenced_sessions, [{session_id: alpha}]);
  assert.equal(storage.getItem('tower-session-refs:pc:a:new:' + root), null);
  assert.equal(h.ctx.selected, created);

  h.ctx.startDraft({root, host: 'codex'});
  assert.equal(h.ctx.addSessionRef(h.tasks[2]), true);
  h.get('draft-discard-btn').dispatch('click');
  assert.equal(storage.getItem('tower-session-refs:pc:a:new:' + root), null);
});

test('已有会话发送与重试携带引用，回显胶囊可跳转，访客禁止检索和渲染', async () => {
  let attempts = 0;
  const h = fixture({respond: () => ++attempts === 1 ? reply({error: '拒绝请求'}, 400) : reply({followup: {status: 'starting'}})});
  h.ctx.addSessionRef(h.tasks[1]);
  h.input('会话问题');
  h.get('form').dispatch('submit');
  await tick();
  const item = h.ctx.optimisticItems(current)[0];
  assert.equal(item.state, 'failed');
  assert.equal(h.get('session-ref-bar').hidden, true);
  assert.deepEqual(h.requests[0].body.referenced_sessions, [{session_id: alpha}]);
  const optimistic = h.ctx.optimisticNode(item);
  assert.ok(optimistic.querySelector('.session-ref-message-chip'));
  optimistic.querySelector('.retry-button').dispatch('click');
  await tick();
  assert.deepEqual(h.requests[1].body.referenced_sessions, [{session_id: alpha}]);

  const serverRef = {...plain(item.referenced_sessions[0]), title: '服务端标题'};
  const outbox = [{requestId: item.requestId, state: 'failed', text: item.text, referenced_sessions: [serverRef]}];
  assert.equal(h.ctx.reconcileOutbox(current, outbox), true);
  assert.equal(h.ctx.optimisticItems(current)[0].referenced_sessions[0].title, '服务端标题');
  const row = {role: 'user', phase: 'final_answer', text: '原始正文', referenced_sessions: [serverRef]};
  const chip = h.ctx.messageNode(row).querySelector('.session-ref-message-chip');
  assert.equal(chip.querySelector('.session-ref-title').textContent, '服务端标题');
  assert.equal(chip.querySelector('.session-ref-project').textContent, 'Alpha 项目');
  chip.dispatch('click');
  assert.deepEqual(h.navigations.at(-1), [alpha, true]);
  h.setGuest(true);
  assert.equal(h.get('session-ref-picker').hidden, true);
  assert.equal(h.get('session-ref-bar').hidden, true);
  h.input('@Alpha');
  h.get('session-ref-picker').dispatch('click');
  await h.debounce();
  assert.equal(h.popup(), null);
  assert.equal(h.ctx.messageNode(row).querySelector('.session-ref-chips'), null);
  assert.equal(h.ctx.optimisticNode(item).querySelector('.session-ref-chips'), null);
  chip.dispatch('click');
  assert.equal(h.navigations.length, 1);
});
