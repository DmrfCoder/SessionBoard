'use strict';

const assert = require('node:assert/strict');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy} = require('./harness/frontend.cjs');

const SID_OLD = '11111111-1111-4111-8111-111111111111';
const SID_NEW = '22222222-2222-4222-8222-222222222222';
const SID_TEAM = '33333333-3333-4333-8333-333333333333';
const SID_AGY = '44444444-4444-4444-8444-444444444444';
const SID_WAIT = '55555555-5555-4555-8555-555555555555';

function matchesSimple(el, part) {
  if (!el || el.tagName === '#TEXT') return false;
  let rest = part.trim();
  if (!rest) return false;
  const tagMatch = /^[a-z0-9-]+/i.exec(rest);
  if (tagMatch) {
    if (el.tagName !== tagMatch[0].toUpperCase()) return false;
    rest = rest.slice(tagMatch[0].length);
  }
  for (const m of rest.matchAll(/#([a-z0-9_-]+)/gi)) {
    if (el.id !== m[1]) return false;
  }
  for (const m of rest.matchAll(/\.([a-z0-9_-]+)/gi)) {
    if (!el.classList.contains(m[1])) return false;
  }
  for (const m of rest.matchAll(/\[([a-z0-9_-]+)(?:="([^"]*)")?\]/gi)) {
    const val = el.getAttribute(m[1]);
    if (val === null || val === undefined) return false;
    if (m[2] !== undefined && val !== m[2]) return false;
  }
  return true;
}

function matchesSelector(el, selector) {
  for (const branch of selector.split(',')) {
    const parts = branch.trim().split(/\s+/).filter(Boolean);
    if (!parts.length) continue;
    if (!matchesSimple(el, parts[parts.length - 1])) continue;
    let cur = el.parentNode;
    let i = parts.length - 2;
    while (i >= 0 && cur) {
      if (matchesSimple(cur, parts[i])) i--;
      cur = cur.parentNode;
    }
    if (i < 0) return true;
  }
  return false;
}

function makeEl(tag = 'div', id = '') {
  const classes = new Set();
  const attrs = new Map();
  const listeners = new Map();
  const el = {
    tagName: String(tag).toUpperCase(),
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
    type: '',
    hidden: false,
    disabled: false,
    checked: false,
    scrollTop: 0,
    get className() { return [...classes].join(' '); },
    set className(v) {
      classes.clear();
      for (const c of String(v || '').split(/\s+/).filter(Boolean)) classes.add(c);
    },
    classList: {
      add(...cs) { for (const c of cs) classes.add(c); },
      remove(...cs) { for (const c of cs) classes.delete(c); },
      toggle(c, force) {
        const next = force === undefined ? !classes.has(c) : !!force;
        if (next) classes.add(c); else classes.delete(c);
        return next;
      },
      contains(c) { return classes.has(c); },
    },
    get childElementCount() { return this.children.filter(c => c.tagName !== '#TEXT').length; },
    get firstChild() { return this.children[0] || null; },
    get firstElementChild() { return this.children.find(c => c.tagName !== '#TEXT') || null; },
    get nextSibling() {
      const sibs = this.parentNode?.children;
      return sibs ? (sibs[sibs.indexOf(this) + 1] || null) : null;
    },
    setAttribute(name, value) {
      attrs.set(name, String(value));
      if (name === 'id') this.id = String(value);
      if (name === 'href') this.href = String(value);
      if (name === 'src') this.src = String(value);
    },
    getAttribute(name) {
      if (attrs.has(name)) return attrs.get(name);
      if (name === 'href' && this.href) return this.href;
      if (name === 'src' && this.src) return this.src;
      if (name.startsWith('data-')) {
        const key = name.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
        if (this.dataset[key] !== undefined) return String(this.dataset[key]);
      }
      return null;
    },
    attributesMap() { return attrs; },
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    },
    insertBefore(node, before) {
      if (!node) return;
      node.remove?.();
      node.parentNode = this;
      const idx = before ? this.children.indexOf(before) : this.children.length;
      this.children.splice(idx >= 0 ? idx : this.children.length, 0, node);
    },
    append(...nodes) {
      for (const n of nodes) this.insertBefore(n, null);
    },
    prepend(...nodes) {
      for (const n of [...nodes].reverse()) this.insertBefore(n, this.children[0] || null);
    },
    replaceChildren(...nodes) {
      for (const child of [...this.children]) child.remove?.();
      this.children = [];
      this.append(...nodes);
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatchEvent(event = {}) {
      const ev = {
        target: this,
        currentTarget: this,
        defaultPrevented: false,
        propagationStopped: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() { this.propagationStopped = true; },
        ...event,
      };
      for (const fn of listeners.get(ev.type) || []) fn(ev);
      return ev;
    },
    focus() { el.focused = true; },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const found = [];
      const walk = node => {
        for (const child of node.children || []) {
          if (matchesSelector(child, sel)) found.push(child);
          walk(child);
        }
      };
      walk(this);
      return found;
    },
  };
  return el;
}

function makeMemoryStorage() {
  const map = new Map();
  return {
    getItem: k => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => { map.set(k, String(v)); },
    removeItem: k => { map.delete(k); },
    _map: map,
  };
}

function assertStrictCspDom(root) {
  const walk = node => {
    if (!node || node.tagName === '#TEXT') return;
    const attrs = node.attributesMap ? node.attributesMap() : new Map();
    for (const key of attrs.keys()) {
      assert.notEqual(key.toLowerCase(), 'style', `inline style attribute forbidden on <${node.tagName}>`);
      assert.ok(!/^on/i.test(key), `inline event handler ${key} forbidden on <${node.tagName}>`);
    }
    if (node.style && typeof node.style === 'object') {
      assert.equal(Object.keys(node.style).length, 0, `inline style property forbidden on <${node.tagName}>`);
    }
    if (typeof node.innerHTML === 'string' && node.innerHTML) {
      assert.doesNotMatch(node.innerHTML, /\bon[a-z]+\s*=/i, 'inline event handler in innerHTML');
      assert.doesNotMatch(node.innerHTML, /\bstyle\s*=/i, 'inline style in innerHTML');
    }
    for (const child of node.children || []) walk(child);
  };
  walk(root);
}

function jsonReply(data, status = 200) {
  const text = JSON.stringify(data);
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => text,
    json: async () => JSON.parse(text),
  };
}

function createSyncFixture({
  initialTasks = [],
  mobile = false,
  fetchHandler,
  worktreeLaunchChoiceImpl = null,
  activeComputerId = 'local',
  computersList = null,
  DateOverride = null,
} = {}) {
  const storage = makeMemoryStorage();
  const els = new Map();
  const getEl = id => {
    if (!els.has(id)) els.set(id, makeEl('div', id));
    return els.get(id);
  };
  const requests = [];
  const prefetched = [];
  const historyStack = [{state: {sbNav: 'list'}, url: '/'}];
  let historyIdx = 0;
  let currentCompId = activeComputerId;
  const switchSubscribers = [];
  const listSubscribers = [];

  const scope = {
    AbortController, setTimeout, clearTimeout,
    Date: DateOverride || Date,
    Math, Number, String, Array, JSON, Map, Set, Object, Promise, Error, Intl, RegExp,
    URLSearchParams, encodeURIComponent,
    crypto: {
      _seq: 0,
      randomUUID() {
        const n = (++this._seq).toString(16).padStart(12, '0');
        return `aaaaaaaa-aaaa-4aaa-8aaa-${n}`;
      },
    },
    URL: {revokeObjectURL() {}},
    Option: function Option(text, value) { return Object.assign(makeEl('option'), {textContent: text, value}); },
    boardBase: '',
    $: getEl,
    list: getEl('list'),
    messages: getEl('messages'),
    location: {pathname: '/', search: ''},
    history: {
      get state() { return historyStack[historyIdx]?.state ?? null; },
      get length() { return historyStack.length; },
      replaceState(st, _t, url) {
        const u = String(url || '/');
        historyStack[historyIdx] = {state: st, url: u};
        const [p, q = ''] = u.split('?');
        scope.location.pathname = p;
        scope.location.search = q ? '?' + q : '';
      },
      pushState(st, _t, url) {
        const u = String(url || '/');
        historyStack.splice(historyIdx + 1);
        historyStack.push({state: st, url: u});
        historyIdx = historyStack.length - 1;
        const [p, q = ''] = u.split('?');
        scope.location.pathname = p;
        scope.location.search = q ? '?' + q : '';
      },
      back() {
        if (historyIdx > 0) {
          historyIdx--;
          const entry = historyStack[historyIdx];
          const [p, q = ''] = entry.url.split('?');
          scope.location.pathname = p;
          scope.location.search = q ? '?' + q : '';
          scope.handlePopState();
        }
      },
    },
    matchMedia: query => {
      if (query.includes('max-width:760px')) return {matches: mobile};
      if (query.includes('min-width:761px')) return {matches: !mobile};
      if (query === '(any-hover:hover)') return {matches: !mobile};
      return {matches: false};
    },
    localStorage: storage,
    document: {
      visibilityState: 'visible',
      body: makeEl('body', 'body'),
      querySelectorAll: () => [],
      getElementById: id => els.get(id) || null,
      createElement: tag => makeEl(tag),
      createTextNode: text => ({tagName: '#TEXT', textContent: String(text)}),
      addEventListener() {},
    },
    addEventListener() {},
    cancelAnimationFrame() {},
    requestAnimationFrame: () => 0,
    conversationScroller: {reset() {}, beforeRender() {}, afterRender() {}, latest() {}},
    messageNodes: new Map(),
    sessionNodeCaches: new Map(),
    optimisticBySession: new Map(),
    confirmationBySession: new Map(),
    readingIds: new Set(),
    markedReadStamps: new Map(),
    pendingPhotos: [],
    clearPendingPhotos() { scope.pendingPhotos = []; },
    renderPendingPhotos() {},
    schedulePromptResize() {},
    closeTransientOverlays() {},
    syncSettingChips() {},
    renderAntigravityTransportControl() {},
    connectEvents() {},
    schedulePoll() {},
    loadModels() {},
    loadUsageLimits() {},
    loadClaudeUsage() {},
    loadAntigravityUsage() {},
    empty: text => Object.assign(makeEl('div'), {className: 'empty', textContent: text}),
    selectedProvider: () => scope.tasks.find(x => x.session_id === scope.selected)?.provider || 'codex',
    showTask() {
      scope.showTaskCalls++;
      if (scope.draft && !scope.selected) scope.renderDraft();
    },
    showTaskCalls: 0,
    renderQuestions() {},
    hostIcon: host => Object.assign(makeEl('span'), {className: 'host-icon host-' + host}),
    dateTime: {format: () => '12:00'},
    antigravityUsesCli: () => false,
    antigravitySidecarTitle: () => 'Tower Sidecar',
    refreshQuestions: async () => {},
    refreshConfirmation: async () => {},
    prefetchSessionIntent(id) { prefetched.push(id); },
    prefetchConversations() {},
    newRequestId: () => 'req-1',
    idPattern: /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/,
    tasks: initialTasks.map(t => ({...t})),
    initialTasksLoaded: true,
    tasksHydratedFromCache: false,
    selected: null,
    draft: null,
    selectionGeneration: 0,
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
    modelCatalog: [],
    serverMessages: [],
    quote: null,
    interruptBusy: false,
    interruptNotice: '',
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
    chosenModel: '',
    chosenEffort: '',
    settingsSignature: '',
    questionGroups: [],
    questionSignature: '',
    questionConnected: false,
    questionLoading: false,
    CLAUDE_MODELS: [['', '默认模型']],
    CLAUDE_EFFORTS: [['', '自动']],
    AGY_MODELS: [['', '默认模型']],
    AGY_EFFORTS: [['', '自动']],
    Tatai: {
      net: {
        request: (path, init) => scope.fetch(path, init),
        upload: (path, body, type) => scope.fetch(path, {method: 'POST', headers: {'Content-Type': type}, body}),
        canStream: () => false,
      },
      computers: {
        activeId: () => currentCompId,
        cacheScopeId: () => currentCompId,
        list: () => computersList || [{id: currentCompId, name: currentCompId, state: 'connected'}],
        reportActiveMetrics() {},
        subscribeSwitch(fn) { switchSubscribers.push(fn); },
        subscribe(fn) { listSubscribers.push(fn); },
      },
      capabilities: {
        get: () => ({pin: true}),
        set() {},
        detectFromSessions() {},
      },
      tabBadge: {
        syncFromComputers() {},
        syncFromTasks() {},
        setConnectionStatus() {},
        setPageTitle() {},
      },
      approvals: {
        selectSession() {},
        syncSession() {},
        loadPermissions() {},
      },
    },
    fetch: async (url, options = {}) => {
      const method = (options.method || 'GET').toUpperCase();
      requests.push({method, url, options, at: Date.now()});
      return await fetchHandler(url, options);
    },
  };
  if (worktreeLaunchChoiceImpl) {
    scope.worktreeLaunchChoice = worktreeLaunchChoiceImpl;
    scope.worktreeErrorCode = err => err?.data?.error_code || err?.data?.code || '';
  }

  vm.createContext(scope);
  vm.runInContext(legacy(
    'board-path.js',
    'api.js',
    'prompt-drafts.js',
    'message-cache.js',
    'hosts.js',
    'task-row.js',
    'task-list.js',
    'outbox.js',
    'conversation.js',
    'sync.js',
    'followups.js',
    'confirmation.js',
    'refresh.js',
    'new-task.js',
    'draft.js',
    'draft-composer.js',
    'navigation.js',
    'computer-switch.js',
  ), scope);

  scope.promptDrafts = scope.createDraftStore(storage, 'codex-session-board-draft:');
  scope.photoDrafts = scope.createPhotoDraftStore(null, {URL: scope.URL});
  scope.boardSnapshotCache = scope.createBoardSnapshotCache(storage);
  scope.messageCache = scope.createMessageCache(null, 30);
  scope.switchPendingPhotos = (prevKey, nextKey) => {
    if (prevKey) scope.photoDrafts.stash(prevKey, scope.pendingPhotos);
    scope.pendingPhotos = nextKey ? scope.photoDrafts.restore(nextKey) : [];
  };
  scope.computerCacheScope = id => (!id || id === 'local' ? '' : 'pc:' + id + ':');

  function switchComputer(nextId, name = nextId) {
    const prevId = currentCompId;
    currentCompId = nextId;
    for (const fn of switchSubscribers) fn({prevId, id: nextId, next: {id: nextId, name}});
  }

  function listSessionIds() {
    return scope.list.querySelectorAll('.task-swipe').map(el => el.dataset.sessionId);
  }

  return {
    scope,
    storage,
    requests,
    prefetched,
    historyStack,
    getEl,
    switchComputer,
    listSessionIds,
  };
}

test('0ms optimistic creating row appears synchronously before any await across Codex, Claude, Team, running filter, and project mode', async () => {
  // 1) Codex + running filter + collapsed project mode auto-expands
  let releaseProjects;
  const projectsGate = new Promise(resolve => { releaseProjects = resolve; });
  let releaseCreate;
  const createGate = new Promise(resolve => { releaseCreate = resolve; });
  const h = createSyncFixture({
    initialTasks: [
      {session_id: SID_OLD, provider: 'codex', project_name: 'Alpha', cwd: '/work/alpha', title: '旧任务', status: 'completed', created_at: 100, updated_at: 100, last_activity_at: 100, prompt_at: 100},
    ],
    fetchHandler: async (url) => {
      if (url.startsWith('/api/projects')) return projectsGate;
      if (url === '/api/threads') return createGate;
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) return jsonReply({sessions: h.scope.tasks.filter(t => !t.is_draft_creating)});
      return jsonReply({messages: [], revision: 0});
    },
  });

  h.scope.setStatusFilter('running');
  h.scope.setListMode('project');
  h.scope.toggleProject('Alpha'); // collapse Alpha before submitting
  h.scope.navigateToDraft({host: 'codex', root: '/work/alpha', name: 'Alpha'});
  const draftId = h.scope.draft.id;
  h.getEl('prompt').value = '修复构建脚本';

  // Submit synchronously (do NOT await yet)
  const sendPromise = h.scope.sendDraft();

  // At 0ms — before /api/projects or /api/threads has resolved!
  assert.equal(h.scope.tasks[0].session_id, 'draft:' + draftId);
  assert.equal(h.scope.tasks[0].draft_id, draftId);
  assert.equal(h.scope.tasks[0].is_draft_creating, true);
  assert.equal(h.scope.tasks[0].status, 'running');
  assert.equal(h.scope.tasks[0].provider, 'codex');
  assert.equal(h.scope.tasks[0].project_name, 'Alpha');
  assert.equal(h.scope.tasks[0].cwd, '/work/alpha');
  assert.equal(h.scope.tasks[0].title, '修复构建脚本');
  assert.ok(h.scope.tasks[0].created_at > 0 && h.scope.tasks[0].prompt_at === h.scope.tasks[0].created_at);
  assert.equal(h.getEl('total').textContent, 2);
  assert.equal(h.getEl('running').textContent, 1);

  // Rendered immediately into #list under running filter & auto-expanded project group!
  assert.deepEqual(h.listSessionIds(), ['draft:' + draftId]);
  const group = h.scope.list.querySelector('.project-group');
  assert.ok(group && !group.classList.contains('collapsed'), 'collapsed project must auto-expand for creating draft');
  assert.equal(group.querySelector('.project-archive').hidden, true, 'project archive button hidden when only creating draft is shown');
  const rowLink = h.scope.list.querySelector('a.task');
  assert.ok(rowLink.classList.contains('selected'), 'creating row must highlight .selected while active draft');
  assert.equal(rowLink.getAttribute('aria-current'), 'true');
  assert.equal(rowLink.querySelector('.state-tag').textContent, '创建中…');
  assert.ok(rowLink.querySelector('.spin-dot'), 'creating row shows spinner dot');
  assertStrictCspDom(h.scope.list);

  // Complete Codex submit cleanly
  releaseProjects(jsonReply({projects: [{projectId: 'p1', rootPath: '/work/alpha'}]}));
  releaseCreate(jsonReply({
    threadId: SID_NEW,
    pending: false,
    session: {
      session_id: SID_NEW, provider: 'codex', project_name: 'Alpha', cwd: '/work/alpha',
      title: '修复构建脚本', auto_title: '修复构建脚本', status: 'running',
      created_at: 200, updated_at: 200, last_activity_at: 200, prompt_at: 200,
    },
  }, 201));
  await sendPromise;
  assert.equal(h.scope.selected, SID_NEW);
  assert.deepEqual(h.listSessionIds(), [SID_NEW]);

  // 2) Claude + Team drafts also appear at 0ms with accurate provider/team metadata
  let releaseClaude;
  const claudeGate = new Promise(resolve => { releaseClaude = resolve; });
  let releaseTeam;
  const teamGate = new Promise(resolve => { releaseTeam = resolve; });
  const h2 = createSyncFixture({
    fetchHandler: async (url, opts = {}) => {
      if (url === '/api/threads') {
        const body = JSON.parse(opts.body);
        return body.host === 'team' ? teamGate : claudeGate;
      }
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) return jsonReply({sessions: []});
      return jsonReply({messages: [], revision: 0});
    },
  });
  h2.scope.setStatusFilter('running');

  // Claude draft
  h2.scope.navigateToDraft({host: 'claude', root: '/work/beta', name: 'Beta', target: {folderPath: '/work/beta', trustFolder: true}});
  const claudeDraftId = h2.scope.draft.id;
  h2.getEl('prompt').value = '用 Claude 分析日志';
  const claudeSend = h2.scope.sendDraft();
  assert.equal(h2.scope.tasks[0].session_id, 'draft:' + claudeDraftId);
  assert.equal(h2.scope.tasks[0].provider, 'claude');
  assert.deepEqual(h2.listSessionIds(), ['draft:' + claudeDraftId]);

  // Switch to a Team draft while Claude is still in flight
  h2.scope.navigateToDraft({host: 'team', root: '/work/gamma', name: 'Gamma', target: {folderPath: '/work/gamma'}});
  h2.scope.draft.team = {
    id: 't1',
    name: '研发编队',
    coordinator_role: 'lead',
    roles: [{id: 'worker', host: 'claude'}, {id: 'lead', host: 'antigravity'}],
  };
  const teamDraftId = h2.scope.draft.id;
  h2.getEl('prompt').value = '协作重构同步链路';
  const teamSend = h2.scope.sendDraft();

  const teamTask = h2.scope.tasks.find(t => t.session_id === 'draft:' + teamDraftId);
  assert.ok(teamTask, 'team creating task appears at 0ms');
  assert.equal(teamTask.provider, 'antigravity', 'team provider inherits coordinator role host');
  assert.equal(teamTask.team.enabled, true);
  assert.equal(teamTask.team.roles.length, 2);
  const teamRow = h2.scope.list.querySelectorAll('.task-swipe').find(n => n.dataset.sessionId === 'draft:' + teamDraftId);
  assert.equal(teamRow.querySelector('.team-row-tag').textContent, '协同 2');
  assert.equal(teamRow.querySelector('a.task').classList.contains('selected'), true);
  assertStrictCspDom(h2.scope.list);

  // Also check status === 'launching' under running filter (respecting !isTaskPending)
  h2.scope.tasks.push(
    {session_id: SID_AGY, provider: 'antigravity', title: '启动中任务', status: 'launching', prompt_at: 50, updated_at: 50},
    {session_id: SID_WAIT, provider: 'codex', title: '待审批启动任务', status: 'launching', needs_approval: true, prompt_at: 40, updated_at: 40},
  );
  h2.scope.renderList(false, true);
  assert.ok(h2.listSessionIds().includes(SID_AGY), 'launching non-pending session included in running filter');
  assert.ok(!h2.listSessionIds().includes(SID_WAIT), 'launching session needing approval excluded from running filter');
  const agyRow = h2.scope.list.querySelectorAll('.task-swipe').find(n => n.dataset.sessionId === SID_AGY);
  assert.equal(agyRow.querySelector('.state-tag').textContent, '创建中…');

  // Photo-only draft appears at 0ms BEFORE photo upload resolves
  let releaseUpload;
  const uploadGate = new Promise(resolve => { releaseUpload = resolve; });
  const hPhoto = createSyncFixture({
    fetchHandler: async (url) => {
      if (url.includes('/uploads')) return uploadGate;
      if (url === '/api/threads') return jsonReply({threadId: SID_NEW, pending: false}, 201);
      return jsonReply({sessions: []});
    },
  });
  hPhoto.scope.navigateToDraft({host: 'codex', root: '/work/pics', name: 'Pics', target: {folderPath: '/work/pics'}});
  const photoDraftId = hPhoto.scope.draft.id;
  hPhoto.scope.pendingPhotos = [{file: {name: 'shot.png'}, type: 'image/png', url: 'blob:shot'}];
  hPhoto.getEl('prompt').value = '';
  const photoSend = hPhoto.scope.sendDraft();
  assert.equal(hPhoto.scope.tasks[0].session_id, 'draft:' + photoDraftId, 'creating row must appear before photo upload resolves');
  assert.equal(hPhoto.scope.tasks[0].title, '查看图片');
  assert.deepEqual(hPhoto.listSessionIds(), ['draft:' + photoDraftId]);
  releaseUpload(jsonReply({image_id: 'img-0.png'}, 201));
  await photoSend;
  assert.equal(hPhoto.scope.selected, SID_NEW);

  releaseClaude(jsonReply({threadId: SID_NEW, pending: false}, 201));
  releaseTeam(jsonReply({threadId: SID_TEAM, pending: false, team: {enabled: true, status: 'running', roles: h2.scope.draft.team.roles}}, 201));
  await Promise.all([claudeSend, teamSend]);
});

test('stale GET /api/sessions preserves creating & promoted rows, promotes with/without data.session, updates boardSnapshotCache, and deduplicates on server confirmation', async () => {
  let nowMs = 1_700_000_000_000;
  class FakeDate extends Date {
    constructor(...args) { super(...(args.length ? args : [nowMs])); }
    static now() { return nowMs; }
  }

  let serverSessions = [
    {session_id: SID_OLD, provider: 'codex', project_name: 'Demo', cwd: '/work/demo', title: '历史会话', status: 'completed', created_at: 100, updated_at: 100, last_activity_at: 100, prompt_at: 100},
  ];
  let releaseCreate;
  const createGate = new Promise(resolve => { releaseCreate = resolve; });
  let releaseStaleSessions;
  const staleSessionsGate = new Promise(resolve => { releaseStaleSessions = resolve; });
  let sessionsCallCount = 0;

  const h = createSyncFixture({
    initialTasks: serverSessions,
    DateOverride: FakeDate,
    fetchHandler: async (url) => {
      if (url === '/api/threads') return createGate;
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) {
        sessionsCallCount++;
        if (sessionsCallCount === 1) return staleSessionsGate; // slow stale in-flight poll!
        return jsonReply({sessions: serverSessions});
      }
      return jsonReply({messages: [], revision: 0});
    },
  });

  // Start an in-flight GET /api/sessions BEFORE creating a session
  const staleRefresh = h.scope.refreshOnce();

  h.scope.navigateToDraft({host: 'codex', root: '/work/demo', name: 'Demo', target: {folderPath: '/work/demo'}});
  const draftId = h.scope.draft.id;
  h.getEl('prompt').value = '带 serverSession 的新任务';
  const sendPromise = h.scope.sendDraft();

  assert.deepEqual(h.listSessionIds(), ['draft:' + draftId, SID_OLD]);

  // A GET /api/sessions completing while sendDraft() is still in flight must preserve draft:<id>
  await h.scope.refreshOnce();
  assert.deepEqual(h.listSessionIds(), ['draft:' + draftId, SID_OLD], 'creating row must survive concurrent /api/sessions refresh');

  // Verify promotion happens BEFORE navigateToTask
  const events = [];
  const origNavigate = h.scope.navigateToTask;
  h.scope.navigateToTask = (id, markRead) => {
    events.push({
      op: 'navigateToTask',
      id,
      hasPromotedInTasks: h.scope.tasks.some(t => t.session_id === id && !t.is_draft_creating),
      hasDraftRow: h.scope.tasks.some(t => t.is_draft_creating),
    });
    return origNavigate(id, markRead);
  };

  const serverSummary = {
    session_id: SID_NEW,
    provider: 'codex',
    project_name: 'Demo',
    cwd: '/work/demo',
    title: '带 serverSession 的新任务',
    auto_title: '带 serverSession 的新任务',
    status: 'running',
    created_at: nowMs / 1000,
    updated_at: nowMs / 1000,
    last_activity_at: nowMs / 1000,
    prompt_at: nowMs / 1000,
  };
  releaseCreate(jsonReply({threadId: SID_NEW, pending: false, session: serverSummary}, 201));
  await sendPromise;

  assert.equal(events.length, 1);
  assert.equal(events[0].id, SID_NEW);
  assert.equal(events[0].hasPromotedInTasks, true, 'promoted session must already exist in tasks before navigateToTask');
  assert.equal(events[0].hasDraftRow, false, 'draft:<id> row must be atomically replaced on promotion');
  assert.deepEqual(h.listSessionIds(), [SID_NEW, SID_OLD]);

  // boardSnapshotCache must contain SID_NEW and zero draft creating rows
  const cached = h.scope.boardSnapshotCache.load('');
  assert.ok(cached.tasks.some(t => t.session_id === SID_NEW), 'boardSnapshotCache updated with promoted session');
  assert.ok(!cached.tasks.some(t => t.session_id.startsWith('draft:')), 'boardSnapshotCache excludes draft creating rows');

  // Now the older in-flight GET /api/sessions (WITHOUT SID_NEW) resolves!
  releaseStaleSessions(jsonReply({sessions: serverSessions}));
  await staleRefresh;
  assert.deepEqual(h.listSessionIds(), [SID_NEW, SID_OLD], 'stale /api/sessions MUST NOT make promoted session flicker or disappear');
  assert.equal(h.scope.tasks.filter(t => t.session_id === SID_NEW).length, 1);

  // Authoritative GET /api/sessions NOW includes SID_NEW -> deduplicates and removes overlay
  serverSessions = [{...serverSummary, title: '服务端确认标题', auto_title: '服务端确认标题'}, ...serverSessions];
  await h.scope.refreshOnce();
  assert.equal(h.scope.tasks.filter(t => t.session_id === SID_NEW).length, 1, 'zero duplicate rows once server confirms');
  assert.equal(h.scope.tasks.find(t => t.session_id === SID_NEW).title, '服务端确认标题');

  // Fallback synthesis WITHOUT data.session (including worktree_wait)
  let releaseFallback;
  const fallbackGate = new Promise(resolve => { releaseFallback = resolve; });
  h.scope.fetch = async (url) => {
    if (url === '/api/threads') return fallbackGate;
    if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) return jsonReply({sessions: serverSessions});
    return jsonReply({messages: [], revision: 0});
  };
  h.scope.navigateToDraft({host: 'codex', root: '/work/demo', name: 'Demo', target: {folderPath: '/work/demo'}});
  h.getEl('prompt').value = '排队等待主仓任务';
  const fallbackSend = h.scope.sendDraft();
  releaseFallback(jsonReply({
    session_id: SID_WAIT,
    queued: true,
    worktree_wait: {status: 'waiting', position: 1},
  }, 202));
  await fallbackSend;

  const waitTask = h.scope.tasks.find(t => t.session_id === SID_WAIT);
  assert.ok(waitTask, 'fallback promotion synthesizes task without data.session');
  assert.equal(waitTask.is_draft_creating, false);
  assert.equal(waitTask.title, '排队等待主仓任务');
  assert.equal(waitTask.status, 'waiting_main');
  assert.deepEqual(waitTask.worktree_wait, {status: 'waiting', position: 1});

  // Still preserved on stale refresh within 30s, then expires cleanly after 30s grace period
  nowMs += 20_000;
  await h.scope.refreshOnce();
  assert.ok(h.scope.tasks.some(t => t.session_id === SID_WAIT), 'preserved within 30s grace window');

  nowMs += 15_000; // 35s elapsed total
  await h.scope.refreshOnce();
  assert.ok(!h.scope.tasks.some(t => t.session_id === SID_WAIT), 'overlay expires cleanly after 30s');
});

test('multi-computer isolation keeps creating & promoted sessions computer-scoped across switches', async () => {
  const remoteSessions = {
    compA: [{session_id: SID_OLD, provider: 'codex', project_name: 'MacA', status: 'completed', prompt_at: 100, updated_at: 100}],
    compB: [{session_id: SID_TEAM, provider: 'claude', project_name: 'MacB', status: 'completed', prompt_at: 100, updated_at: 100}],
  };
  let activeFetchComp = 'compA';
  const h = createSyncFixture({
    initialTasks: remoteSessions.compA,
    activeComputerId: 'compA',
    computersList: [
      {id: 'compA', name: 'MacA', state: 'connected'},
      {id: 'compB', name: 'MacB', state: 'connected'},
    ],
    fetchHandler: async (url) => {
      if (url === '/api/threads') {
        return jsonReply({
          threadId: SID_NEW,
          pending: false,
          session: {session_id: SID_NEW, provider: 'codex', project_name: 'MacA', title: 'A 新任务', status: 'running', prompt_at: 200, updated_at: 200},
        }, 201);
      }
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) return jsonReply({sessions: remoteSessions[activeFetchComp]});
      return jsonReply({messages: [], revision: 0});
    },
  });

  h.scope.markTasksOwnedByActiveComputer();
  h.scope.navigateToDraft({host: 'codex', root: '/work/maca', name: 'MacA', target: {folderPath: '/work/maca'}});
  h.getEl('prompt').value = 'A 新任务';
  await h.scope.sendDraft();
  assert.ok(h.scope.tasks.some(t => t.session_id === SID_NEW));

  // Switch A -> B: SID_NEW must NOT appear on compB
  activeFetchComp = 'compB';
  h.switchComputer('compB', 'MacB');
  await h.scope.refreshOnce();
  assert.deepEqual(h.listSessionIds(), [SID_TEAM], 'compA pending new session must not bleed into compB');

  // Switch B -> A (while compA server list is STILL stale without SID_NEW): SID_NEW reappears immediately!
  activeFetchComp = 'compA';
  h.switchComputer('compA', 'MacA');
  assert.ok(h.scope.tasks.some(t => t.session_id === SID_NEW), 'returning to compA re-applies promoted overlay');
  assert.equal(h.scope.selected, SID_NEW, 'returning to compA restores selection on promoted session');

  // Stale refresh on compA still preserves SID_NEW
  await h.scope.refreshOnce();
  assert.ok(h.scope.tasks.some(t => t.session_id === SID_NEW));
});

test('rollback removes creating row cleanly on POST error and on 409 worktree dialog cancel with zero ghost rows', async () => {
  // 1) POST /api/threads 503 failure
  let releaseFail;
  const failGate = new Promise(resolve => { releaseFail = resolve; });
  const h = createSyncFixture({
    initialTasks: [{session_id: SID_OLD, provider: 'codex', project_name: 'Demo', title: '已有任务', status: 'completed', prompt_at: 100, updated_at: 100}],
    fetchHandler: async (url) => {
      if (url === '/api/threads') return failGate;
      return jsonReply({sessions: []});
    },
  });

  h.scope.navigateToDraft({host: 'codex', root: '/work/demo', name: 'Demo', target: {folderPath: '/work/demo'}});
  const firstDraftId = h.scope.draft.id;
  h.getEl('prompt').value = '会失败的消息';
  const sendFail = h.scope.sendDraft();
  assert.deepEqual(h.listSessionIds(), ['draft:' + firstDraftId, SID_OLD]);
  assert.equal(h.getEl('total').textContent, 2);
  assert.equal(h.getEl('running').textContent, 1);

  releaseFail(jsonReply({error: '后端暂时不可用'}, 503));
  await sendFail;

  assert.deepEqual(h.listSessionIds(), [SID_OLD], 'failed submit must remove creating ghost row');
  assert.equal(h.getEl('total').textContent, 1);
  assert.equal(h.getEl('running').textContent, 0);
  assert.equal(h.getEl('prompt').value, '会失败的消息', 'prompt restored on error');
  assert.equal(h.scope.draft.error, '后端暂时不可用');
  assert.notEqual(h.scope.draft.id, firstDraftId, 'draft id regenerated for clean retry');

  // 2) 409 worktree_disk_confirm_required -> user cancels dialog (worktreeLaunchChoice returns null)
  let worktreeCalls = 0;
  const h2 = createSyncFixture({
    initialTasks: [{session_id: SID_OLD, provider: 'codex', project_name: 'Demo', title: '已有任务', status: 'completed', prompt_at: 100, updated_at: 100}],
    worktreeLaunchChoiceImpl: async (_wt, forcedPreflight) => {
      worktreeCalls++;
      if (!forcedPreflight) return {worktree_mode: 'worktree'};
      return null; // User cancelled 409 disk confirmation modal!
    },
    fetchHandler: async (url) => {
      if (url === '/api/threads') {
        return jsonReply({error_code: 'worktree_disk_confirm_required', preflight: {is_git_repo: true}}, 409);
      }
      return jsonReply({sessions: []});
    },
  });

  h2.scope.navigateToDraft({host: 'codex', root: '/work/demo', name: 'Demo', target: {folderPath: '/work/demo'}, worktree: {cwd: '/work/demo'}});
  const wtDraftId = h2.scope.draft.id;
  h2.getEl('prompt').value = '取消 worktree 弹窗';
  const sendCancel = h2.scope.sendDraft();
  assert.deepEqual(h2.listSessionIds(), ['draft:' + wtDraftId, SID_OLD], 'appears at 0ms before worktree check');

  await sendCancel;
  assert.equal(worktreeCalls, 2);
  assert.deepEqual(h2.listSessionIds(), [SID_OLD], 'cancelling 409 worktree dialog removes creating row with zero ghosts');
  assert.equal(h2.getEl('prompt').value, '取消 worktree 弹窗');
  assert.equal(h2.scope.draft.error, '');

  // 3) Failure after user switched away to SID_OLD still removes ghost row without stealing focus
  let releaseBgFail;
  const bgFailGate = new Promise(resolve => { releaseBgFail = resolve; });
  const h3 = createSyncFixture({
    initialTasks: [{session_id: SID_OLD, provider: 'codex', project_name: 'Demo', title: '已有任务', status: 'completed', prompt_at: 100, updated_at: 100}],
    fetchHandler: async (url) => {
      if (url === '/api/threads') return bgFailGate;
      return jsonReply({sessions: [], messages: [], revision: 0});
    },
  });
  h3.scope.navigateToDraft({host: 'codex', root: '/work/demo', name: 'Demo', target: {folderPath: '/work/demo'}});
  const bgDraftId = h3.scope.draft.id;
  h3.getEl('prompt').value = '切走后失败的任务';
  const bgSend = h3.scope.sendDraft();
  h3.scope.navigateToTask(SID_OLD, true);
  assert.deepEqual(h3.listSessionIds(), ['draft:' + bgDraftId, SID_OLD]);
  releaseBgFail(jsonReply({error: '创建超时'}, 500));
  await bgSend;
  assert.equal(h3.scope.selected, SID_OLD, 'failed background draft must not steal focus');
  assert.deepEqual(h3.listSessionIds(), [SID_OLD], 'failed background draft removes ghost row cleanly');
});

test('creating row interaction disables prefetch/actions/swipe, never fetches /messages, and cleanly returns to draft on desktop & mobile', async () => {
  for (const mobile of [false, true]) {
    let releaseCreate;
    const createGate = new Promise(resolve => { releaseCreate = resolve; });
    const h = createSyncFixture({
      mobile,
      initialTasks: [
        {session_id: SID_OLD, provider: 'codex', project_name: 'Demo', cwd: '/work/demo', title: '已有会话', status: 'completed', prompt_at: 100, updated_at: 100},
      ],
      fetchHandler: async (url) => {
        if (url === '/api/threads') return createGate;
        if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) return jsonReply({sessions: h.scope.tasks.filter(t => !t.is_draft_creating)});
        return jsonReply({messages: [], revision: 0});
      },
    });

    h.scope.navigateToDraft({host: 'codex', root: '/work/demo', name: 'Demo', target: {folderPath: '/work/demo'}});
    const activeDraft = h.scope.draft;
    const draftId = activeDraft.id;
    h.getEl('prompt').value = '点回创建中的草稿';
    const sendPromise = h.scope.sendDraft();

    const creatingWrap = h.scope.list.querySelectorAll('.task-swipe').find(w => w.dataset.sessionId === 'draft:' + draftId);
    assert.equal(creatingWrap.dataset.trayCount, '0', 'swipe tray disabled on creating row');
    assert.equal(creatingWrap.querySelector('.task-swipe-tray'), null);
    assert.equal(creatingWrap.querySelector('.row-actions'), null, 'pin/rename/archive buttons hidden on creating row');

    // Programmatic pin/archive/rename on draft:<id> must be no-ops
    await h.scope.setPinned('draft:' + draftId, true);
    await h.scope.setArchived('draft:' + draftId, true);
    h.scope.startRowTitleEdit('draft:' + draftId);
    assert.ok(!h.requests.some(r => r.url.includes('draft:')), 'zero API requests for draft:<id>');

    // Hover & pointerdown must NOT trigger prefetchSessionIntent
    const rowLink = creatingWrap.querySelector('a.task');
    assert.equal(rowLink.classList.contains('selected'), true);
    rowLink.dispatchEvent({type: 'pointerdown', button: 0, isPrimary: true});
    rowLink.dispatchEvent({type: 'mouseenter', pointerType: 'mouse'});
    assert.equal(h.prefetched.length, 0, 'prefetchSessionIntent must NEVER fire on is_draft_creating');

    // Navigate away from the draft (mobile -> Back to list; desktop -> select SID_OLD)
    if (mobile) {
      h.scope.navigateBackToList();
      assert.equal(h.scope.draft, null);
      assert.equal(h.getEl('shell').classList.contains('mobile-detail'), false);
    } else {
      h.scope.navigateToTask(SID_OLD, true);
      assert.equal(h.scope.selected, SID_OLD);
      assert.equal(h.scope.draft, null);
    }

    // List repaints because renderList signature includes draft?.id -> creating row is no longer .selected
    const unhighlightedLink = h.scope.list.querySelectorAll('.task-swipe').find(w => w.dataset.sessionId === 'draft:' + draftId).querySelector('a.task');
    assert.equal(unhighlightedLink.classList.contains('selected'), false, 'creating row unhighlights when draft is inactive');

    const reqCountBeforeClick = h.requests.length;
    // Click creating row -> returns cleanly to draftRef with ZERO /messages fetch for draft:...
    unhighlightedLink.dispatchEvent({type: 'click'});
    assert.equal(h.scope.draft, activeDraft, 'clicking creating row restores original in-flight draftRef');
    assert.equal(h.scope.selected, null);
    assert.equal(h.getEl('shell').classList.contains('mobile-detail'), true);
    assert.equal(h.scope.document.body.classList.contains('drafting'), true);
    assert.equal(h.requests.slice(reqCountBeforeClick).filter(r => r.url.includes('/messages')).length, 0);
    assert.ok(!h.requests.some(r => r.url.includes('/api/sessions/draft:')));

    // Direct navigateToTask('draft:...') also routes safely without fetching /messages
    h.scope.navigateToTask('draft:' + draftId, true);
    assert.equal(h.scope.draft, activeDraft);
    assert.equal(h.scope.selected, null);
    assert.ok(!h.requests.some(r => r.url.includes('/api/sessions/draft:')));

    releaseCreate(jsonReply({threadId: SID_NEW, pending: false}, 201));
    await sendPromise;
    assert.equal(h.scope.selected, SID_NEW);
  }
});

test('switching away during submit still promotes row, records optimistic item, clears draft store, refreshes, and never steals focus', async () => {
  let releaseCreate;
  const createGate = new Promise(resolve => { releaseCreate = resolve; });
  let refreshCount = 0;
  const h = createSyncFixture({
    initialTasks: [
      {session_id: SID_OLD, provider: 'codex', project_name: 'Demo', cwd: '/work/demo', title: '正在看的任务', status: 'completed', prompt_at: 100, updated_at: 100},
    ],
    fetchHandler: async (url) => {
      if (url === '/api/threads') return createGate;
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) {
        refreshCount++;
        return jsonReply({sessions: [h.scope.tasks.find(t => t.session_id === SID_OLD)]});
      }
      return jsonReply({messages: [], revision: 0});
    },
  });

  h.scope.navigateToDraft({host: 'codex', root: '/work/demo', name: 'Demo', target: {folderPath: '/work/demo'}});
  const draftId = h.scope.draft.id;
  h.getEl('prompt').value = '后台创建任务';
  const sendPromise = h.scope.sendDraft();

  // User switches to SID_OLD while POST /api/threads is in flight
  h.scope.navigateToTask(SID_OLD, true);
  assert.equal(h.scope.selected, SID_OLD);
  assert.equal(h.scope.draft, null);
  assert.equal(h.scope.promptDrafts.load('new:/work/demo'), '后台创建任务', 'endDraft stashed text in case of failure');
  assert.deepEqual(h.listSessionIds(), ['draft:' + draftId, SID_OLD]);

  releaseCreate(jsonReply({
    threadId: SID_NEW,
    pending: false,
    session: {
      session_id: SID_NEW, provider: 'codex', project_name: 'Demo', cwd: '/work/demo',
      title: '后台创建任务', status: 'running', created_at: 200, updated_at: 200, last_activity_at: 200, prompt_at: 200,
    },
  }, 201));
  await sendPromise;

  // Focus NOT stolen!
  assert.equal(h.scope.selected, SID_OLD, 'must NOT steal focus away from SID_OLD');
  assert.equal(h.scope.draft, null);
  // Row seamlessly promoted in list!
  assert.deepEqual(h.listSessionIds(), [SID_NEW, SID_OLD]);
  // Optimistic item handed off to SID_NEW so opening it shows sent message immediately!
  const opt = h.scope.optimisticItems(SID_NEW);
  assert.equal(opt.length, 1);
  assert.equal(opt[0].text, '后台创建任务');
  assert.equal(opt[0].state, 'sent');
  // Stashed draft cleared & refresh triggered
  assert.equal(h.scope.promptDrafts.load('new:/work/demo'), '');
  assert.ok(refreshCount >= 1, 'refresh() triggered after background promotion');
});

test('awaitNewSession polls at 150ms, propagates info.session immediately without extra refresh, exits on ready/stale, and enforces 20s timeout', async () => {
  // 1) Fast 150ms convergence + info.session propagation skips redundant refresh()
  let launchPolls = 0;
  let refreshCalls = 0;
  const agySummary = {
    session_id: SID_AGY, provider: 'antigravity', project_name: 'Agy', title: 'Agy 任务',
    status: 'running', created_at: 300, updated_at: 300, last_activity_at: 300, prompt_at: 300,
  };
  const h = createSyncFixture({
    fetchHandler: async (url) => {
      if (url === '/api/antigravity-launch/launch-fast') {
        launchPolls++;
        return jsonReply({threadId: SID_AGY, session: agySummary});
      }
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) {
        refreshCalls++;
        return jsonReply({sessions: []});
      }
      return jsonReply({});
    },
  });

  const data1 = {pending: true, hostId: 'antigravity', launchId: 'launch-fast'};
  const t0 = Date.now();
  await h.scope.awaitNewSession(data1, () => true);
  const elapsed = Date.now() - t0;
  assert.equal(launchPolls, 1);
  assert.equal(data1.threadId, SID_AGY);
  assert.deepEqual(data1.session, agySummary, 'info.session propagated from /api/antigravity-launch');
  assert.equal(refreshCalls, 0, 'exits immediately once data.threadId + data.session are present without extra refresh');
  assert.ok(elapsed < 450, `expected 150ms fast poll convergence, took ${elapsed}ms`);

  // 1b) When /api/antigravity-launch returns threadId without info.session, falls back to refresh() and exits once in tasks
  let fallbackRefreshes = 0;
  const hFallback = createSyncFixture({
    fetchHandler: async (url) => {
      if (url === '/api/antigravity-launch/launch-nosession') {
        return jsonReply({threadId: SID_AGY});
      }
      if ((url === '/api/sessions' || url.startsWith('/api/sessions?'))) {
        fallbackRefreshes++;
        return jsonReply({sessions: [{session_id: SID_AGY, provider: 'antigravity', status: 'running'}]});
      }
      return jsonReply({});
    },
  });
  const data1b = {pending: true, hostId: 'antigravity', launchId: 'launch-nosession'};
  await hFallback.scope.awaitNewSession(data1b, () => true);
  assert.equal(data1b.threadId, SID_AGY);
  assert.equal(fallbackRefreshes, 1, 'falls back to refresh() when info.session is absent and exits once present in tasks');

  // 2) Exits immediately in ~0ms if data.threadId is already bound with data.session or already in tasks
  const data2 = {pending: true, hostId: 'claude', threadId: SID_NEW, session: {session_id: SID_NEW}};
  const t1 = Date.now();
  await h.scope.awaitNewSession(data2, () => true);
  assert.ok(Date.now() - t1 < 50, 'already-ready session exits immediately without sleeping');

  h.scope.tasks = [{session_id: SID_OLD, provider: 'claude', status: 'running'}];
  const data3 = {pending: true, hostId: 'claude', threadId: SID_OLD};
  const t2 = Date.now();
  await h.scope.awaitNewSession(data3, () => true);
  assert.ok(Date.now() - t2 < 50, 'session already in tasks exits immediately');

  // 3) Exits quietly without throwing if stillCurrent() turns false mid-wait
  let alive = true;
  const data4 = {pending: true, hostId: 'antigravity', launchId: 'launch-never'};
  const hStale = createSyncFixture({
    fetchHandler: async () => jsonReply({}),
  });
  setTimeout(() => { alive = false; }, 30);
  await hStale.scope.awaitNewSession(data4, () => alive);
  assert.equal(data4.threadId, undefined);

  // 4) Enforces ~20s total deadline when never ready (verified cleanly with fake clock + immediate timer)
  let fakeNow = 1_000_000;
  class ClockDate extends Date {
    constructor(...args) { super(...(args.length ? args : [fakeNow])); }
    static now() { return fakeNow; }
  }
  const pollDelays = [];
  const hTimeout = createSyncFixture({
    DateOverride: ClockDate,
    fetchHandler: async () => jsonReply({sessions: []}),
  });
  hTimeout.scope.setTimeout = (fn, ms) => {
    if (ms === 150) {
      pollDelays.push(ms);
      fakeNow += ms;
      fn();
    }
    return 1;
  };
  hTimeout.scope.clearTimeout = () => {};
  const data5 = {pending: true, hostId: 'antigravity', launchId: 'launch-timeout'};
  await assert.rejects(
    () => hTimeout.scope.awaitNewSession(data5, () => true),
    /Antigravity 桌面端会话启动超时/,
  );
  assert.ok(pollDelays.length >= 130 && pollDelays.length <= 134, `expected ~20s total timeout (~133 polls at 150ms), got ${pollDelays.length}`);
});
