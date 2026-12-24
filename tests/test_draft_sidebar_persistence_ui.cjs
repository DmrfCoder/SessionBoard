'use strict';

const assert = require('node:assert/strict');
const {test} = require('node:test');
const vm = require('node:vm');
const {randomUUID} = require('node:crypto');
const {legacy, page} = require('./harness/frontend.cjs');

const existingId = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
const createdId = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
const alpha = {root: '/work/alpha', name: 'Alpha'};
const beta = {root: '/work/beta', name: 'Beta'};
const vars = x => JSON.parse(JSON.stringify(x));
const noop = () => {};

function makeElement(tagName = 'div') {
  const attributes = new Map();
  const listeners = new Map();
  const element = {
    tagName, className: '', textContent: '', value: '', children: [], dataset: {}, style: {},
    hidden: true, scrollTop: 0,
    get options() { return this.children; },
    add(option) { this.append(option); },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    contains(node) { return this === node || this.children.some(child => child.contains?.(node)); },
    querySelector(selector) {
      const name = selector.slice(1);
      for (const child of this.children) {
        if (child.classList?.contains(name)) return child;
        const nested = child.querySelector?.(selector);
        if (nested) return nested;
      }
      return null;
    },
    setAttribute(name, value) { attributes.set(name, String(value)); },
    getAttribute(name) { return attributes.get(name) ?? null; },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatch(type) {
      const event = {target: this, stopped: false, stopPropagation() { this.stopped = true; }};
      for (const fn of listeners.get(type) || []) fn(event);
      return event;
    },
    focus: noop,
    classList: {
      contains(name) { return element.className.split(' ').includes(name); },
      toggle(name, enabled) {
        const classes = new Set(element.className.split(' ').filter(Boolean));
        if (enabled) classes.add(name);
        else classes.delete(name);
        element.className = [...classes].join(' ');
      },
      add(name) { this.toggle(name, true); },
      remove(name) { this.toggle(name, false); },
    },
  };
  return element;
}

function makeStorage() {
  const values = new Map();
  return {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key),
  };
}

function fixture({
  storage = makeStorage(), photoRecords = new Map(), device = 'local',
  guest = false, mobile = false, create = async () => ({threadId: createdId}), preflight,
} = {}) {
  const elements = new Map();
  const get = id => {
    if (!elements.has(id)) elements.set(id, makeElement());
    return elements.get(id);
  };
  const textNode = text => ({textContent: text});
  const html = new URL('http://board.test/');
  const history = {state: null, length: 1};
  history.replaceState = (state, unused, url) => {
    history.state = state;
    html.search = new URL(url, html).search;
  };
  history.pushState = (state, unused, url) => {
    history.length++;
    history.replaceState(state, unused, url);
  };
  history.back = () => {
    history.replaceState({sbNav: 'list'}, '', '/');
    ctx.handlePopState();
  };
  const loadedTasks = [{session_id: existingId, title: '已有会话', provider: 'codex', status: 'completed'}];
  const ctx = vm.createContext({
    $: get, document: {body: makeElement('body'), createElement: makeElement, createTextNode: textNode, addEventListener: noop},
    localStorage: storage, location: html, history, addEventListener: noop,
    list: get('list'), messages: get('messages'), boardBase: '', boardPath: path => path,
    crypto: {randomUUID}, URL, URLSearchParams, File, Blob, Event, Option: function Option(text, value) { Object.assign(this, {text, value}); },
    setTimeout, clearTimeout, setInterval: noop, requestAnimationFrame: noop, cancelAnimationFrame: noop,
    idPattern: /^[0-9a-f-]{36}$/, finalOnlyKey: 'final:', isShareGuest: () => guest,
    matchMedia: query => ({matches: query.includes('max-width') ? mobile : !mobile}),
    selected: null, draft: null, tasks: loadedTasks, pendingPhotos: [],
    modelCatalog: [{id: 'gpt-test', efforts: ['high']}],
    CLAUDE_MODELS: [['','默认'], ['sonnet','Sonnet']], CLAUDE_EFFORTS: [['','自动'], ['high','高']],
    messageNodes: new Map(), optimisticBySession: new Map(), confirmationBySession: new Map(),
    selectionGeneration: 0, settingsSignature: '', listSignature: '', pollTimer: null, kickTimer: null,
    messagesAbort: null, antigravityStatus: null, initialTasksLoaded: true, finalOnly: false,
    empty: textNode, optimisticNode: () => makeElement(),
    conversationScroller: {reset: noop, afterRender: noop, latest: noop},
    showTask: () => {if (ctx.draft) ctx.renderDraft();},
    closeTransientOverlays: noop, schedulePromptResize: noop, showCachedConversation: noop,
    renderQuestions: noop, refreshQuestions: noop, refreshMessages: noop, refreshFollowup: noop,
    refreshConfirmation: noop, refresh: noop, loadModels: noop, loadUsageLimits: noop,
    loadClaudeUsage: noop, loadAidenUsage: noop, loadAntigravityUsage: noop, schedulePoll: noop, connectEvents: noop,
    syncSettingChips: noop, renderAntigravityTransportControl: noop, antigravityUsesCli: () => false,
    hostIcon: host => Object.assign(makeElement('span'), {className: 'host-icon', textContent: host}),
    providerName: host => host,
    worktreeNode: (tag, text, className) => Object.assign(makeElement(tag), {textContent: text, className}),
    updateWorktreeChoice: (container, previous, opts) => previous || {...opts, container, autoMerge: true, baseRef: ''},
    renderWorktreeChoice: noop, refreshWorktreeChoice: noop, disposeWorktreeChoice: noop,
    worktreeLaunchChoice: async () => ({}),
    ensureDraftTeamConfig: draft => draft.team ||= {id: 'team-default', roles: []},
    awaitNewSession: async () => {},
    optimisticItems: id => {
      if (!ctx.optimisticBySession.has(id)) ctx.optimisticBySession.set(id, []);
      return ctx.optimisticBySession.get(id);
    },
    async fetch(path, options) {
      if (path === '/api/worktrees/preflight' && preflight) {
        return {ok: true, status: 200, text: async () => JSON.stringify(preflight)};
      }
      assert.equal(path, '/api/threads');
      const data = await create(JSON.parse(options.body));
      return {ok: !data.error, status: data.error ? 503 : 201, text: async () => JSON.stringify(data)};
    },
    Tatai: {
      computers: {activeId: () => device},
      net: {canStream: () => false, upload: async () => ({ok: true, text: async () => '{"image_id":"img1"}'})},
      toast: {show: noop},
    },
  });
  vm.runInContext(legacy('api.js', 'prompt-drafts.js', 'task-list.js', 'photos.js', 'draft.js',
    'draft-composer.js', 'navigation.js', 'computer-switch.js', 'message-cache.js'), ctx);
  if (preflight) vm.runInContext(legacy('worktree.js'), ctx);
  ctx.promptDrafts = ctx.createDraftStore(storage, 'codex-session-board-draft:');
  ctx.photoDrafts = ctx.createPhotoDraftStore({
    get: async key => photoRecords.get(key),
    put: async (key, records) => {photoRecords.set(key, records);},
    remove: async key => {photoRecords.delete(key);},
  }, {URL});
  // The real list renderer still handles view/filter changes; ordinary session row internals are unrelated here.
  ctx.listTools = () => [];
  ctx.listRows = () => [];
  ctx.syncContentSearch = noop;
  vm.runInContext(legacy('boot.js'), ctx);

  const dock = get('draft-dock');
  const rows = () => dock.querySelector('.draft-dock-list')?.children || [];
  return {
    ctx, get, dock, rows, history, storage, photoRecords,
    open(preset = alpha) {ctx.navigateToDraft(preset);},
    input(text) {get('prompt').value = text; get('prompt').dispatch('input');},
    addPhoto(name) {ctx.addPhotos([new File(['photo'], name, {type: 'image/png'})]);},
    resume(index = 0) {rows()[index].querySelector('.draft-dock-open').dispatch('click');},
    switchDevice(next) {
      const prevId = device;
      device = next;
      ctx.handleComputerSwitched({prevId, id: next});
    },
    setGuest(value) {guest = value; ctx.renderList();},
  };
}

test('草稿固定在会话列表上方，切走后可恢复内容和配置', () => {
  assert.match(page(), /class="listlabel".*<section id="draft-dock" class="draft-dock" aria-label="新建会话草稿" hidden><\/section>\s*<nav id="list"/s);
  const h = fixture();
  h.open({...alpha, host: 'codex'});
  assert.equal(h.dock.hidden, false);
  assert.equal(h.rows()[0].querySelector('.draft-dock-preview').textContent, '未输入内容 · 新会话');
  assert.equal(h.rows()[0].classList.contains('selected'), true);
  const id = h.ctx.draft.id;
  h.get('messages').children[0].children[2].children.find(button => button.dataset.host === 'claude').dispatch('click');
  h.addPhoto('alpha.png');
  assert.equal(h.rows()[0].querySelector('.draft-dock-preview').textContent, '附件图片 (1)');
  h.input('第一行\n第二行');
  const team = {id: 'my-team', roles: [{id: 'reviewer', host: 'claude'}]};
  Object.assign(h.ctx.draft, {model: 'sonnet', effort: 'high', team, teamCustomized: true, target: {folderPath: alpha.root}});
  Object.assign(h.ctx.draft.worktree, {manualMode: 'worktree', autoMerge: false, autoMergeManual: true, baseRef: 'topic'});
  h.ctx.renderDraftComposer();
  h.ctx.navigateToTask(existingId);
  assert.equal(h.rows()[0].classList.contains('selected'), false);
  assert.equal(h.rows()[0].querySelector('.draft-dock-preview').textContent, '第一行');
  assert.equal(h.rows()[0].querySelector('.host-icon').textContent, 'claude');
  assert.equal(h.get('draft-discard-btn').hidden, true);
  vm.runInContext("listMode='project'; hostFilter='trae'; statusFilter='running'; renderList()", h.ctx);
  assert.equal(h.dock.hidden, false);
  assert.equal(h.ctx.tasks.length, 1);

  h.resume();
  assert.equal(h.ctx.draft.id, id);
  assert.equal(h.ctx.draft.host, 'claude');
  assert.equal(h.ctx.draft.model, 'sonnet');
  assert.equal(h.ctx.draft.effort, 'high');
  assert.deepEqual(vars(h.ctx.draft.team), team);
  assert.equal(h.ctx.draft.teamCustomized, true);
  assert.equal(h.ctx.draft.worktree.manualMode, 'worktree');
  assert.equal(h.ctx.draft.worktree.autoMerge, false);
  assert.equal(h.ctx.draft.worktree.baseRef, 'topic');
  assert.equal(h.get('prompt').value, '第一行\n第二行');
  assert.equal(h.ctx.pendingPhotos[0].file.name, 'alpha.png');

  h.open({...alpha, host: 'team', preserveHostIfExisting: true});
  assert.equal(h.ctx.draft.id, id);
  assert.equal(h.ctx.draft.host, 'claude');
  h.open({...alpha, host: 'codex'});
  assert.equal(h.ctx.draft.id, id);
  assert.equal(h.ctx.draft.host, 'codex');
  assert.equal(h.ctx.draft.model, '');
  assert.equal(h.ctx.draft.effort, '');
  assert.equal(h.get('prompt').value, '第一行\n第二行');
  h.open(beta);
  assert.equal(h.rows().length, 2);
  assert.equal(h.rows()[0].querySelector('.draft-dock-project').textContent, 'Beta');
  assert.equal(h.get('prompt').value, '');
  assert.equal(h.ctx.pendingPhotos.length, 0);
});

test('草稿重新打开后保留自动部署选择，预检刷新沿用手动选择', async () => {
  const preflight = {ok: true, is_git_repo: true, current_branch: 'main', default_auto_deploy_after_merge: true};
  const h = fixture({preflight});
  h.open({...alpha, host: 'codex'});
  const choice = () => h.ctx.draft.worktree;
  const checkbox = () => choice().container.children
    .find(label => label.children?.[0]?.dataset?.wtControl === 'auto-deploy')?.children[0];
  choice().startPreflight();
  await choice().pending;
  assert.equal(checkbox().checked, true);
  checkbox().checked = false;
  checkbox().dispatch('change');
  choice().container.dispatch('change');
  assert.equal(h.ctx.getOpenDrafts()[0].worktreeAutoDeploy, false);
  h.ctx.navigateToTask(existingId);
  h.resume();
  await choice().pending;
  assert.equal(checkbox().checked, false);
  await h.ctx.refreshWorktreeChoice(choice(), {immediate: true});
  assert.equal(checkbox().checked, false);

  h.ctx.navigateToTask(existingId);
  const picker = h.ctx.updateWorktreeChoice(makeElement('div'), null, {cwd: alpha.root, host: 'codex'});
  picker.autoDeploy = true;
  picker.autoDeployManual = true;
  h.open({...alpha, host: 'codex', worktree: picker});
  assert.equal(h.ctx.draft.worktree, picker);
  assert.equal(checkbox().checked, true);
});

test('刷新恢复草稿和照片，弃稿清空兼容存储，访客隐藏草稿区', async () => {
  const first = fixture({mobile: true});
  first.open();
  first.input('换页后继续');
  first.addPhoto('saved.png');
  await new Promise(setImmediate);
  const id = first.ctx.draft.id;
  const h = fixture({storage: first.storage, photoRecords: first.photoRecords, mobile: true});
  assert.equal(h.rows()[0].querySelector('.draft-dock-preview').textContent, '换页后继续');
  h.setGuest(true);
  assert.equal(h.dock.hidden, true);
  assert.equal(h.rows().length, 0);
  h.setGuest(false);
  h.resume();
  await new Promise(setImmediate);
  assert.equal(h.ctx.draft.id, id);
  assert.equal(h.history.length, 2);
  assert.equal(h.get('prompt').value, '换页后继续');
  assert.equal(h.ctx.pendingPhotos[0].file.name, 'saved.png');

  h.get('draft-discard-btn').dispatch('click');
  assert.equal(h.dock.hidden, true);
  assert.equal(h.ctx.draft, null);
  assert.equal(h.history.state.sbNav, 'list');
  assert.equal(h.ctx.promptDrafts.load('new:' + alpha.root), '');
  assert.equal(h.photoRecords.has('new:' + alpha.root), false);
  h.open();
  h.input('删除后清空');
  h.open(beta);
  assert.equal(h.rows()[1].querySelector('.draft-dock-close').dispatch('click').stopped, true);
  assert.equal(h.ctx.draft.root, beta.root);
  h.open();
  assert.equal(h.get('prompt').value, '');
  assert.equal(h.ctx.pendingPhotos.length, 0);
});

test('切换电脑隔离同一项目的草稿、正文和照片', () => {
  const h = fixture({device: 'a'});
  h.open({...alpha, host: 'claude'});
  h.input('电脑 A');
  h.addPhoto('a.png');
  const idA = h.ctx.draft.id;
  h.get('prompt').value += '，切机前的最后编辑';
  h.switchDevice('b');
  assert.equal(h.dock.hidden, true);
  h.open({...alpha, host: 'codex'});
  assert.equal(h.get('prompt').value, '');
  assert.equal(h.ctx.pendingPhotos.length, 0);
  h.input('电脑 B');
  h.addPhoto('b.png');
  h.switchDevice('a');
  assert.equal(h.rows()[0].querySelector('.draft-dock-preview').textContent, '电脑 A，切机前的最后编辑');
  h.resume();
  assert.equal(h.ctx.draft.id, idA);
  assert.equal(h.ctx.draft.host, 'claude');
  assert.equal(h.get('prompt').value, '电脑 A，切机前的最后编辑');
  assert.equal(h.ctx.pendingPhotos[0].file.name, 'a.png');
  h.switchDevice('b');
  h.resume();
  assert.equal(h.get('prompt').value, '电脑 B');
  assert.equal(h.ctx.pendingPhotos[0].file.name, 'b.png');
  assert.equal(JSON.parse(h.storage.getItem('tower-open-drafts:pc:a:')).length, 1);
  assert.equal(JSON.parse(h.storage.getItem('tower-open-drafts:pc:b:')).length, 1);
});

test('发送中只出现创建行，后台失败可从侧栏重试，创建成功清空草稿', async () => {
  let finish;
  const create = () => new Promise(resolve => {finish = resolve;});
  const h = fixture({create});
  h.open({...alpha, host: 'codex'});
  h.input('  带照片的草稿  ');
  h.addPhoto('retry.png');
  const failed = h.ctx.sendDraft();
  assert.equal(h.dock.hidden, true);
  assert.equal(h.get('draft-discard-btn').hidden, true);
  assert.equal(h.ctx.tasks.filter(task => task.is_draft_creating).length, 1);
  h.ctx.navigateToTask(existingId);
  await new Promise(setImmediate);
  finish({error: '创建失败'});
  await failed;
  assert.equal(h.ctx.selected, existingId);
  assert.equal(h.dock.hidden, false);
  h.resume();
  assert.equal(h.get('prompt').value, '  带照片的草稿  ');
  assert.equal(h.ctx.pendingPhotos[0].file.name, 'retry.png');
  const sent = h.ctx.sendDraft();
  await new Promise(setImmediate);
  finish({threadId: createdId});
  await sent;
  assert.equal(h.ctx.selected, createdId);
  assert.equal(h.dock.hidden, true);
  assert.equal(h.ctx.promptDrafts.load('new:' + alpha.root), '');
  assert.equal(h.photoRecords.has('new:' + alpha.root), false);
});

test('切换电脑后收到创建成功回执，只清理发起端的草稿', async () => {
  let finish;
  const h = fixture({device: 'a', create: () => new Promise(resolve => {finish = resolve;})});
  h.open({...alpha, host: 'codex'});
  h.input('电脑 A 发起会话');
  const sent = h.ctx.sendDraft();
  await new Promise(setImmediate);
  h.switchDevice('b');
  h.open({...alpha, host: 'claude'});
  h.input('电脑 B 的独立草稿');
  finish({threadId: createdId});
  await sent;
  assert.equal(h.get('prompt').value, '电脑 B 的独立草稿');
  assert.equal(h.ctx.draft.host, 'claude');
  assert.equal(h.storage.getItem('tower-open-drafts:pc:a:'), null);
  assert.equal(h.storage.getItem('codex-session-board-draft:pc:a:new:' + alpha.root), null);
  h.switchDevice('a');
  assert.equal(h.dock.hidden, true);
});

test('localStorage 不可用时仍保留每台电脑最近八条草稿', () => {
  const h = fixture({storage: {
    getItem: () => {throw Error('blocked');},
    setItem: () => {throw Error('blocked');},
    removeItem: noop,
  }});
  for (let i = 0; i < 10; i++) {
    h.open({root: '/work/' + i, name: String(i)});
    h.input('草稿 ' + i);
  }
  assert.equal(h.rows().length, 8);
  assert.equal(h.rows()[0].querySelector('.draft-dock-preview').textContent, '草稿 9');
  assert.equal(h.rows()[7].querySelector('.draft-dock-preview').textContent, '草稿 2');
  h.ctx.navigateToTask(existingId);
  h.resume();
  assert.equal(h.get('prompt').value, '草稿 9');
});

test('新建编队草稿默认折叠，选择保持折叠，切回团队重置折叠并提交记忆', async () => {
  const h = fixture();
  const memories = [];
  let opts;
  h.ctx.loadTeamCatalog = noop;
  h.ctx.rememberLastTeamPresetId = id => memories.push(id);
  h.ctx.buildCompactTeamEditor = (team, update, options) => {
    opts = {team, update, ...options};
    return makeElement();
  };
  h.open({...alpha, host: 'team'});
  assert.equal(h.ctx.draft.teamDetailsExpanded, false);
  assert.equal(opts.collapsible, true);
  assert.equal(opts.expanded, false);
  opts.team.id = 'chosen';
  opts.onSelectPreset('chosen');
  opts.update();
  assert.equal(opts.expanded, false);
  opts.onToggleExpanded(true);
  assert.equal(opts.expanded, true);
  opts.onToggleExpanded(false);
  assert.equal(opts.expanded, false);
  const hostButton = host => h.get('messages').children[0].children[2].children.find(button => button.dataset.host === host);
  opts.onToggleExpanded(true);
  hostButton('codex').dispatch('click');
  hostButton('team').dispatch('click');
  assert.equal(opts.expanded, false);
  opts.team.id = 'submitted';
  h.input('创建编队会话');
  await h.ctx.sendDraft();
  assert.deepEqual(memories, ['chosen', 'submitted']);
});
