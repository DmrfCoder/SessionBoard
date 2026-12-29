'use strict';

const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {test} = require('node:test');
const vm = require('node:vm');
const path = require('node:path');

const web = file => readFileSync(path.join(__dirname, '../web/src', file), 'utf8');

class Element {
  constructor(tagName) {
    this.tagName = tagName;
    this.children = [];
    this.dataset = {};
    this.attributes = {};
    this.className = '';
    this.classList = {
      add: name => { this.className += ' ' + name; },
      contains: name => this.className.split(' ').includes(name),
      toggle() {},
    };
    this.listeners = {};
    this.text = '';
    this.hidden = false;
  }
  get textContent() { return this.text + this.children.map(child => child.textContent).join(''); }
  set textContent(value) { this.text = String(value); this.children = []; }
  get childElementCount() { return this.children.length; }
  get firstElementChild() { return this.children[0]; }
  set innerHTML(value) {
    // Existing main-list icons use fixed SVG. Dock content must use text nodes.
    assert.match(this.className, /^(project-folder|status-icon |row-pin|pin-indicator|pinned-group-icon|recent-finished-icon)/);
    assert.match(value, /^<svg /);
  }
  setAttribute(name, value) {
    assert.notEqual(name, 'style');
    this.attributes[name] = String(value);
  }
  addEventListener(name, run) { this.listeners[name] = run; }
  insertBefore(child, reference) {
    child.remove();
    child.parentNode = this;
    this.children.splice(reference ? this.children.indexOf(reference) : this.children.length, 0, child);
  }
  remove() {
    if (this.parentNode) {
      this.parentNode.children.splice(this.parentNode.children.indexOf(this), 1);
      this.parentNode = null;
    }
  }
  append(...children) { for (const child of children) this.insertBefore(child, null); }
  prepend(...children) { for (const child of children) this.insertBefore(child, this.children[0]); }
  replaceChildren(...children) {
    for (const child of [...this.children]) child.remove();
    this.text = '';
    this.append(...children);
  }
  click() { return (this.onclick || this.listeners.click)({preventDefault() {}, stopPropagation() {}}); }
  scrollIntoView(options) { this.scrolledTo = options.block; }
  findAll(predicate) {
    return this.children.flatMap(child => [
      ...(predicate(child) ? [child] : []), ...child.findAll(predicate),
    ]);
  }
  querySelector(selector) { return this.findAll(child => child.classList.contains(selector.slice(1)))[0]; }
}

function setup(tasks) {
  const requests = [];
  const navigated = [];
  const ids = {
    'integrator-dock': 'section', 'integrator-dock-toggle': 'button', 'integrator-dock-title': 'span',
    'integrator-dock-list': 'div', 'integrator-dock-count': 'span', 'integrator-dock-summary': 'span',
    'total': 'strong', 'running': 'strong', 'list': 'nav', 'list-quick-utils': 'div', 'host-filters-slot': 'div', 'status-filters-slot': 'div',
  };
  const elements = Object.fromEntries(Object.entries(ids).map(([id, tag]) => [id, new Element(tag)]));
  const doc = {
    createElement: tag => new Element(tag), querySelectorAll: () => [],
    createTextNode: text => Object.assign(new Element('#text'), {textContent: text}),
  };
  const context = vm.createContext({
    document: doc, $: id => elements[id] || null,
    localStorage: {getItem: key => key === 'board-list-mode' ? 'project' : null, setItem() {}},
    tasks, selected: null, list: elements.list, listSignature: '', draft: null,
    boardPath: value => value,
    navigateToTask(id) { navigated.push(id); context.selected = id; context.renderList(); },
    hostIcon: () => new Element('span'),
    dateTime: new Intl.DateTimeFormat('zh-CN'),
    matchMedia: () => ({matches: false}),
    // Leave search debounce queued. Tests can deliver message hits explicitly.
    setTimeout: () => 1, clearTimeout() {},
    fetch: async (url, options) => {
      requests.push({url, body: JSON.parse(options.body)});
      return {ok: true};
    },
    fetchBoardJson: async () => ({sessions: context.tasks}),
    serverMessages: [], showTask() {}, prefetchConversations() {},
    syncFailed: false, shownStamp: '', lastMessagesAt: 0,
    refreshQuestions() {}, refreshMessages() {}, refreshFollowup() {}, showSync() {},
  });
  const files = ['i18n', 'task-row', 'worktree', 'task-list', 'conversation', 'refresh', 'draft'];
  vm.runInContext(files.map(name => web('legacy/' + name + '.js')).join('\n'), context);
  return {
    context, requests, navigated, elements,
    dock: elements['integrator-dock'], toggle: elements['integrator-dock-toggle'],
    dockList: elements['integrator-dock-list'], summary: elements['integrator-dock-summary'],
  };
}

function task(id, fields = {}) {
  return {session_id: id, title: id, project_name: '示例仓库', project_root: '/team/repo',
    status: 'completed', created_at: 1733540000, updated_at: 1733540000, ...fields};
}

function integrator(id, info = {}, fields = {}) {
  return task(id, {is_repo_integrator: true, integrator: info, ...fields});
}

function setupDesktopStartup(tasks, {search = '', hydratedSelectedId = null} = {}) {
  const {context} = setup(tasks);
  const selections = [];
  Object.assign(context, {
    matchMedia: query => ({matches: query === '(min-width:761px)'}),
    location: {pathname: '/', search},
    history: {length: 1, replaceState(state) { this.state = state; }},
    boardBase: '', URLSearchParams, idPattern: /^[\w-]+$/,
    hydratedSelectedId,
  });
  vm.runInContext(web('legacy/navigation.js'), context);
  // Exercise startup navigation and URL resolution, without fetching conversation details.
  context.select = (id, markAsRead) => {
    selections.push({id, markAsRead});
    context.selected = id;
  };
  return {context, selections};
}

const rows = root => root.findAll(child => child.classList.contains('task-swipe')).map(row => row.dataset.sessionId);
const dockIds = dock => dock.children.map(row => row.dataset.sessionId);

test('v2 cold hydration puts unread completed integrators in the dock on the first frame', () => {
  const {context, elements, dock, dockList, summary, toggle} = setup([]);
  vm.runInContext(web('legacy/message-cache.js'), context);
  // Load the real hydration entry without starting timers, navigation or network requests.
  vm.runInContext(web('legacy/boot.js').split("$('approve').addEventListener")[0], context);
  const records=new Map();
  const storage={getItem:key=>records.get(key),setItem:(key,value)=>records.set(key,value),removeItem:key=>records.delete(key)};
  context.boardSnapshotCache=context.createBoardSnapshotCache(storage);
  const entries=[
    integrator('session-board',{status:'deploying',active_batch:{batch_seq:8,state:'started',job_ids:['a','b']}},
      {unread:true,project_name:'SessionBoard'}),
    integrator('personal-ai',{status:'idle',last_deployed_commit:'1234567890'},
      {unread:true,project_name:'PersonalAI'}),
    task('ordinary-unread',{unread:true}),
    task('ordinary-running',{status:'running'}),
    task('ordinary-launching',{status:'launching'}),
    task('ordinary-deploy',{worktree_deploy_running:true}),
    task('archived-running',{status:'running',board_archived:true}),
  ];
  context.tasksHydratedFromCache=false;
  context.boardSnapshotCache.save('',{tasks:entries});
  assert.equal(context.boardSnapshotCache.load('').tasks.length,entries.length);
  context.hydrateInitialBoardCache();
  assert.equal(context.tasksHydratedFromCache,true);
  assert.equal(elements.total.textContent,'5');
  assert.equal(elements.running.textContent,'3');
  context.setListMode('recent');
  vm.runInContext("statusFilter='running'",context);
  context.renderList();
  assert.ok(rows(elements.list).includes('ordinary-unread'),'unread ordinary completion remains in recent finished');
  assert.ok(!rows(elements.list).some(id=>['session-board','personal-ai'].includes(id)));
  const recent=elements.list.querySelector('.recent-finished-group');
  assert.ok(recent);
  assert.deepEqual(rows(recent),['ordinary-unread']);
  assert.equal(dock.hidden,false);
  assert.equal(elements['integrator-dock-count'].textContent,'2');
  assert.equal(toggle.dataset.tone,'deploying');
  assert.equal(summary.textContent,'1 个发布中');
  // Expand for inspection without a refresh or server response.
  toggle.click();
  assert.deepEqual(dockIds(dockList),['session-board','personal-ai']);
  assert.equal(dockList.children[0].querySelector('.integrator-dock-subtitle').textContent,'第 8 批发布中（含 2 笔改动）');
  assert.equal(dockList.children[1].querySelector('.integrator-dock-subtitle').textContent,'空闲 · 已部署 12345678');
});

test('computer switching restores the v2 dock and prefers ordinary sessions for missing selections', () => {
  const entry=integrator('deploy',{status:'deploying',active_batch:{batch_seq:4,state:'started',batch_size:1}});
  const archived=task('archived',{board_archived:true});
  const ordinary=task('ordinary');
  for(const [items,selected,expected] of [
    [[entry,archived,ordinary],null,'ordinary'],
    [[entry,archived,ordinary],'missing','ordinary'],
    [[entry,archived],null,'archived'],
    [[entry],null,'deploy'],
    [[entry,ordinary],'deploy','deploy'],
  ]){
    const {context,elements,dock}=setup([]);
    elements.shell=new Element('div');
    const selections=[];
    Object.assign(context,{
      Tatai:{computers:{activeId:()=> 'remote',subscribeSwitch(){}}},
      promptDrafts:{save(){}},pollTimer:null,kickTimer:null,eventSource:null,
      messagesAbort:null,messagesBusy:null,messagesAgain:false,refreshBusy:null,refreshAgain:false,
      staleSince:0,lastSelectedSyncSig:'',lastSelectedRunning:null,selectionGeneration:0,
      messageNodes:new Map(),confirmationBySession:new Map(),optimisticBySession:new Map(),
      matchMedia:()=>({matches:true}),connectEvents(){},schedulePoll(){},
      refresh(){},loadModels(){},loadUsageLimits(){},loadClaudeUsage(){},loadAntigravityUsage(){},
      select(id){selections.push(id);context.selected=id},
    });
    vm.runInContext(web('legacy/message-cache.js')+'\n'+web('legacy/computer-switch.js'),context);
    const records=new Map();
    const storage={getItem:key=>records.get(key),setItem:(key,value)=>records.set(key,value),removeItem:key=>records.delete(key)};
    context.boardSnapshotCache=context.createBoardSnapshotCache(storage);
    context.boardSnapshotCache.save('pc:remote:',{tasks:items,selected});
    assert.ok(records.has('tatai.board.tasksCache.v2:pc:remote:'));
    context.handleComputerSwitched({id:'remote'});
    assert.deepEqual(selections,[expected]);
    assert.equal(dock.hidden,false);
    assert.equal(elements['integrator-dock-count'].textContent,'1');
    assert.equal(elements['integrator-dock-toggle'].dataset.tone,'deploying');
    assert.ok(!rows(elements.list).includes('deploy'));
  }
});

test('integrators never enter recent, pinned, project, search, status or archived results', () => {
  const active = integrator('integrator', {}, {pinned: true, status: 'running', unread: true, provider: 'claude'});
  const archived = integrator('archived-integrator', {}, {board_archived: true, project_root: '/other', unread: true});
  const ordinary = task('ordinary');
  const {context, elements} = setup([active, ordinary, archived]);

  context.renderList();
  assert.deepEqual(rows(elements.list), ['ordinary']);
  assert.equal(elements.list.querySelector('.project-count').textContent, '1');
  assert.equal(elements.list.querySelector('.project-unread'), undefined);
  assert.equal(elements['host-filters-slot'].hidden, true);
  assert.equal(elements['status-filters-slot'].querySelector('.status-filter-archived').textContent, '已归档0');
  assert.equal(elements.list.querySelector('.status-filter-archived'), undefined);
  assert.equal(elements['list-quick-utils'].querySelector('.archive-toggle'), undefined);
  assert.equal(elements.list.querySelector('.pinned-group'), undefined);

  context.setListMode('recent');
  assert.deepEqual(rows(elements.list), ['ordinary']);
  context.setTaskSearch('integrator');
  vm.runInContext("contentSearchHits.set('integrator',{snippet:'found',match_count:2})", context);
  context.renderList();
  assert.deepEqual(rows(elements.list), []);
  context.setTaskSearch('');
  context.setStatusFilter('running');
  assert.deepEqual(rows(elements.list), []);
  active.status = 'completed';
  vm.runInContext("runningRecentFinished.set('integrator',Date.now())", context);
  context.renderList();
  assert.equal(elements.list.querySelector('.recent-finished-group'), undefined);
  context.setStatusFilter('unread');
  assert.deepEqual(rows(elements.list), []);
  context.setStatusFilter('archived');
  assert.deepEqual(rows(elements.list), []);
});

test('pending integrator popups appear in every pending list mode and return to the deployment dock after resolution', () => {
  const active = integrator('deploy', {status: 'deploying'}, {status: 'running', pinned: true, unread: true});
  const {context, elements, toggle, dockList, summary, navigated, requests} = setup([active, task('ordinary')]);
  const filter = status => elements['status-filters-slot'].findAll(node => node.dataset.status === status)[0];
  const pending = () => filter('pending');
  for (const [signal, value, label] of [
    ['pending_questions', [{id: 'question'}], '待回答'],
    ['pending_approvals', 2, '待审批'],
    ['needs_input', true, '等待你处理'],
  ]) {
    context.setStatusFilter('all');
    active[signal] = value;
    context.renderList();
    assert.deepEqual(rows(elements.list), ['ordinary']);
    assert.equal(pending().querySelector('.filter-count').textContent, '1');
    assert.ok(pending().classList.contains('has-attention'));
    assert.equal(toggle.dataset.tone, 'pending');
    assert.equal(summary.textContent, '1 个待处理');
    toggle.click();
    assert.match(dockList.querySelector('.integrator-dock-subtitle').textContent, new RegExp(label));
    toggle.click();
    pending().click();
    for (const mode of ['recent', 'project', 'group']) {
      context.setListMode(mode);
      assert.deepEqual(rows(elements.list), ['deploy']);
      const wrap = elements.list.querySelector('.task-swipe');
      assert.equal(wrap.dataset.trayCount, '0');
      assert.equal(wrap.querySelector('.task-integrator-badge').textContent, '集成与发布');
      assert.ok(wrap.querySelector('.ask-dot'));
      const subtitle = wrap.querySelector('.task-integrator-subtitle');
      assert.ok(subtitle.classList.contains('is-pending'));
      assert.match(subtitle.textContent, new RegExp(label));
      for (const action of ['row-pin', 'row-rename', 'row-archive', 'task-swipe-tray']) {
        assert.equal(wrap.querySelector('.' + action), undefined);
      }
      assert.equal(elements.list.querySelector('.pinned-group'), undefined);
      if (mode === 'project') assert.equal(elements.list.querySelector('.project-archive').hidden, true);
      wrap.querySelector('.task').click();
      assert.equal(navigated.at(-1), 'deploy');
      assert.equal(elements.list.querySelector('.task').attributes['aria-current'], 'true');
    }
    delete active[signal];
    context.renderList();
    assert.deepEqual(rows(elements.list), []);
    assert.equal(pending().querySelector('.filter-count'), undefined);
    assert.equal(pending().classList.contains('has-attention'), false);
    assert.equal(toggle.dataset.tone, 'deploying');
    assert.equal(summary.textContent, '1 个发布中');
  }
  assert.deepEqual(requests, []);
});

test('pending filters render when the only session is a deployment awaiting approval', () => {
  const {context, elements} = setup([integrator('deploy', {status: 'deploying'}, {needs_approval: true})]);
  context.initialTasksLoaded = false;
  context.renderList();
  const pending = elements['status-filters-slot'].findAll(node => node.dataset.status === 'pending')[0];
  assert.equal(pending.textContent, '待处理1');
  pending.click();
  assert.deepEqual(rows(elements.list), ['deploy']);
});

test('project batch archive removes the empty project and skips integrators', async () => {
  const active = integrator('integrator', {}, {pinned: true});
  const ordinary = task('ordinary');
  const {context, requests, elements, dock} = setup([active, ordinary, integrator('other', {}, {project_root: '/other'})]);
  context.renderList();
  const archive = elements.list.querySelector('.project-archive');
  await archive.click();
  assert.deepEqual(requests, [{url: '/api/sessions/ordinary/archive', body: {archived: true}}]);
  assert.equal(active.board_archived, undefined);
  assert.equal(elements.list.querySelector('.project-group'), undefined);
  assert.equal(dock.hidden, false);
  await context.setProjectArchived([active], true);
  assert.equal(requests.length, 1);
  context.setStatusFilter('archived');
  assert.deepEqual(rows(elements.list), ['ordinary']);
});

test('polling and draft creation count only ordinary sessions in the sidebar totals', async () => {
  const active = integrator('integrator', {status: 'deploying'}, {status: 'running'});
  const {context, elements} = setup([active, task('running-task', {status: 'running'}), task('done')]);
  await context.refreshOnce();
  assert.equal(elements.total.textContent, '2');
  assert.equal(elements.running.textContent, '1');
  assert.equal(elements['integrator-dock-summary'].textContent, '1 个发布中');
  context.tasks = [active, task('draft-1', {is_draft_creating: true})];
  context.renderPendingNewSessions();
  assert.equal(elements.total.textContent, '1');
  assert.equal(elements.running.textContent, '1');
});

test('desktop refresh defaults to the first ordinary session after integrators and pending drafts', async () => {
  const entry = integrator('integrator');
  const mixed = [entry, task('creating', {is_draft_creating: true}), task('ordinary')];
  for (const [tasks, search, expected] of [
    [mixed, '', 'ordinary'],
    [mixed, '?task=integrator', 'integrator'],
    [[entry], '', 'integrator'],
  ]) {
    const {context, selections} = setupDesktopStartup(tasks, {search});
    await context.refreshOnce();
    assert.deepEqual(selections, [{id: expected, markAsRead: true}]);
  }
});

test('desktop cached navigation defaults to the first unarchived ordinary session', () => {
  const entry = integrator('integrator');
  const mixed = [entry, task('archived', {board_archived: true}), task('ordinary')];
  for (const [tasks, options, expected] of [
    [mixed, {}, 'ordinary'],
    [mixed, {search: '?task=integrator'}, 'integrator'],
    [mixed, {hydratedSelectedId: 'integrator'}, 'integrator'],
    [[entry], {}, 'integrator'],
    [[task('archived', {board_archived: true})], {}, 'archived'],
  ]) {
    const {context, selections} = setupDesktopStartup(tasks, options);
    context.initNavigation();
    assert.deepEqual(selections, [{id: expected, markAsRead: true}]);
    assert.equal(context.history.state.taskId, expected);
  }
});

test('dock hides without integrators and polling only updates its header while collapsed', () => {
  const ordinary = task('ordinary');
  const info = {status: 'idle'};
  const entry = integrator('integrator', info);
  const {context, elements, dock, toggle, dockList, summary} = setup([ordinary]);
  context.renderList();
  const mainRow = elements.list.querySelector('.task-swipe');
  assert.equal(dock.hidden, true);
  context.tasks = [ordinary, entry];
  context.renderList();
  assert.equal(dock.hidden, false);
  assert.equal(elements['integrator-dock-count'].textContent, '1');
  for (const [fields, tone, label] of [
    [{}, 'idle', '全部空闲'],
    [{pending_merge_count: 3, pending_deploy_count: 2}, 'queued', '待合回 3 · 待部署 2'],
    [{pending_merge_count: 0, pending_deploy_count: 0, pending: true}, 'queued', '1 个排队'],
    [{pending: false, status: 'deploying'}, 'deploying', '1 个发布中'],
    [{status: 'blocked'}, 'blocked', '1 个受阻'],
  ]) {
    Object.assign(info, fields);
    context.renderList();
    assert.equal(toggle.dataset.tone, tone);
    assert.equal(summary.textContent, label);
    assert.equal(toggle.attributes['aria-expanded'], 'false');
    assert.equal(dockList.hidden, true);
    assert.equal(elements.list.querySelector('.task-swipe'), mainRow);
  }
  toggle.click();
  assert.equal(dockList.hidden, false);
  toggle.click();
  info.status = 'idle';
  context.renderList();
  assert.equal(dockList.hidden, true);
  context.tasks = [ordinary];
  context.renderList();
  assert.equal(dock.hidden, true);
});

test('expanded rows sort by severity and project, navigate without actions and refresh in place', () => {
  const info = {status: 'idle', last_deployed_commit: '123456789abcdef'};
  const entry = integrator('idle', info, {project_name: '<img src=x>'});
  const queued = integrator('queued', {pending_deploy_count: 2});
  const publishing = integrator('publishing', {status: 'deploying'});
  const b = integrator('blocked-b', {status: 'blocked'}, {project_name: 'Repo B'});
  const a = integrator('blocked-a', {status: 'blocked'}, {project_name: 'Repo A'});
  const {context, toggle, dockList, navigated, summary} = setup([entry, queued, b, publishing, a]);
  context.renderList();
  assert.equal(summary.textContent, '2 个受阻');
  toggle.click();
  assert.equal(toggle.attributes['aria-expanded'], 'true');
  assert.deepEqual(dockIds(dockList), ['blocked-a', 'blocked-b', 'publishing', 'queued', 'idle']);
  const row = dockList.children.at(-1);
  assert.equal(row.tagName, 'a');
  assert.equal(row.href, '/?task=idle');
  assert.deepEqual(row.children.map(el => el.className), ['integrator-dock-dot', 'integrator-dock-row-text']);
  assert.equal(row.querySelector('.integrator-dock-project').textContent, '<img src=x>');
  assert.equal(row.querySelector('.integrator-dock-subtitle').textContent, '空闲 · 已部署 12345678');
  assert.deepEqual(dockList.findAll(el => el.tagName === 'button'), []);
  row.click();
  assert.deepEqual(navigated, ['idle']);
  assert.equal(row.attributes['aria-current'], 'page');

  Object.assign(info, {status: 'deploying', active_batch: {batch_seq: 8, batch_size: 2, state: 'started'}});
  context.renderList();
  assert.equal(dockList.hidden, false);
  assert.deepEqual(dockIds(dockList), ['blocked-a', 'blocked-b', 'idle', 'publishing', 'queued']);
  assert.equal(dockList.children[2], row);
  assert.equal(row.dataset.tone, 'deploying');
  assert.equal(row.querySelector('.integrator-dock-subtitle').textContent, '第 8 批发布中（含 2 笔改动）');
  entry.awaiting = 'question';
  context.renderList();
  assert.equal(row.querySelector('.integrator-dock-subtitle').textContent, '第 8 批发布中（含 2 笔改动） · 待回答');
  assert.equal(context.taskStatusLabel(entry, true), '第 8 批发布中（含 2 笔改动） · 待回答');
  delete entry.awaiting;
  context.navigateToTask('queued');
  assert.equal(row.attributes['aria-current'], 'false');
  assert.equal(dockList.children.at(-1).attributes['aria-current'], 'page');
});

test('only the explicit Worktree handoff reveals and anchors an integrator selected through navigation', () => {
  const entry = integrator('integrator', {status: 'deploying'});
  const {context, toggle, dockList, dock, navigated} = setup([task('ordinary'), entry]);
  context.navigateToTask('integrator');
  assert.equal(dockList.hidden, true);
  context.openWorktreeBatch('integrator', 'batch-2', 2);
  assert.equal(toggle.attributes['aria-expanded'], 'true');
  assert.equal(dockList.children[0].attributes['aria-current'], 'page');
  assert.equal(dockList.children[0].scrolledTo, 'nearest');
  assert.equal(vm.runInContext('pendingWorktreeBatch.batchId', context), 'batch-2');

  context.tasks = [];
  toggle.click();
  context.openWorktreeBatch('arrives-on-poll', null, null);
  assert.equal(dock.hidden, true);
  context.tasks = [integrator('arrives-on-poll')];
  context.renderList();
  assert.equal(dockList.hidden, false);
  assert.equal(dockList.children[0].attributes['aria-current'], 'page');
  assert.equal(dockList.children[0].scrolledTo, 'nearest');
  assert.deepEqual(navigated, ['integrator', 'integrator', 'arrives-on-poll']);
});

test('dock markup, styles and localized strings preserve CSP and touch targets', () => {
  const html = web('index.html');
  const dock = html.match(/<nav id="list"[^]*?<\/nav>\s*(<section id="integrator-dock"[^]*?<\/section>)\s*<footer class="sidebar-footer"/)?.[1];
  assert.ok(dock, 'dock sits between the main list and quota footer');
  assert.match(dock, /<section[^>]+ hidden>/);
  assert.match(dock, /aria-expanded="false" aria-controls="integrator-dock-list"/);
  assert.match(dock, /id="integrator-dock-list"[^>]+ hidden>/);
  assert.doesNotMatch(dock, /\b(?:style|on\w+)\s*=/i);
  const js = web('legacy/task-list.js').split('const integratorDockTones=')[1].split('function unarchivedPool')[0];
  assert.doesNotMatch(js, /innerHTML|outerHTML|insertAdjacentHTML|\.style\b|setAttribute\(['"]style/);
  const css = web('styles/worktree.css');
  assert.match(css, /\.integrator-dock-list\s*\{[^}]*max-height:[^}]*overflow-y:\s*auto/);
  assert.match(css, /@media \(pointer: coarse\)\s*\{[^}]*integrator-dock-row[^}]*min-height:\s*44px/);
  for (const locale of ['zh-CN', 'en-US']) {
    const dictionary = web('i18n/' + locale + '.js');
    assert.match(dictionary, /integratorDock:\s*\{[^}]*title:/);
    for (const key of ['expand', 'collapse', 'pending', 'blocked', 'deploying', 'queued', 'pendingMerge', 'pendingDeploy', 'idle']) {
      assert.ok(dictionary.match(/integratorDock: \{[^]*?\n  \},/)[0].includes(key + ':'));
    }
  }
});

test('dock subtitle shows 待空闲安装 instead of 已发布 for deferred blocked batches', () => {
  const entry = integrator('deferred-integrator', {
    status: 'blocked',
    blocked_batch: {batch_id: 'b-9', batch_seq: 9, state: 'blocked', deferred_install: {status: 'waiting'}},
    latest_batch: {batch_id: 'b-9', batch_seq: 9, state: 'blocked', deferred_install: {status: 'waiting'}},
  });
  const {context, toggle, dockList} = setup([task('ordinary'), entry]);
  context.renderList();
  toggle.click();
  assert.equal(dockList.children[0].querySelector('.integrator-dock-subtitle').textContent, '第 9 批待空闲安装');
});

test('the sidebar redraws for handoff suppression and callback badges without a session status change', () => {
  const callback = {batch_seq: 7, batch_state: 'started', state: 'armed'};
  const origin = task('origin', {handoff_report_pending: true, worktree: {deploy_callback: callback}});
  const {context, elements} = setup([origin]);
  const render = (status, badge) => {
    context.renderList();
    assert.equal(elements.list.querySelector('.state-tag').textContent, status);
    assert.equal(elements.list.querySelector('.async-watch-tag')?.textContent, badge);
  };

  render('第 7 批部署中', '部署中 · 待回调');
  callback.batch_seq = null;
  render('等待部署回调', '部署中 · 待回调');
  origin.handoff_report_pending = false;
  callback.state = 'pending';
  render('已完成', '回调待投递');
  callback.state = 'failed';
  render('已完成', '回调失败');
  origin.status = 'running';
  origin.last_activity_at = Date.now() / 1000;
  render('正在执行', undefined);
});
