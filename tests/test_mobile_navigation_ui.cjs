const assert = require('node:assert/strict');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy} = require('./harness/frontend.cjs');

const navSlices = legacy('board-path.js', 'api.js', 'task-row.js', 'task-list.js', 'task-list-bindings.js', 'messages.js',
  'markdown.js', 'outbox.js', 'draft.js', 'draft-composer.js', 'overlays.js', 'overlay-bindings.js', 'navigation.js',
  'new-task-modal-bindings.js');

const TASK_A = '11111111-1111-4111-8111-111111111111';
const TASK_B = '22222222-2222-4222-8222-222222222222';
const TASK_C = '33333333-3333-4333-8333-333333333333';
const TASK_NEW = '44444444-4444-4444-8444-444444444444';

function matchesSimple(el, part) {
  if (!el || el.tagName === '#TEXT') return false;
  let rest = part.trim();
  if (!rest) return false;
  const tagMatch = /^[a-z0-9-]+/i.exec(rest);
  if (tagMatch) {
    if (el.tagName !== tagMatch[0].toUpperCase()) return false;
    rest = rest.slice(tagMatch[0].length);
  }
  const idMatches = [...rest.matchAll(/#([a-z0-9_-]+)/gi)];
  for (const m of idMatches) {
    if (el.id !== m[1]) return false;
  }
  const classMatches = [...rest.matchAll(/\.([a-z0-9_-]+)/gi)];
  for (const m of classMatches) {
    if (!el.classList.contains(m[1])) return false;
  }
  const attrMatches = [...rest.matchAll(/\[([a-z0-9_-]+)(?:="([^"]*)")?\]/gi)];
  for (const m of attrMatches) {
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

function makeEl(tag, {id = '', onClassChange = null} = {}) {
  const classes = new Set();
  const attrs = new Map();
  const listeners = new Map();
  const el = {
    tagName: tag.toUpperCase(),
    id,
    parentNode: null,
    children: [],
    dataset: {},
    style: {},
    textContent: '',
    value: '',
    title: '',
    href: '',
    src: '',
    currentSrc: '',
    alt: '',
    target: '',
    rel: '',
    type: '',
    hidden: false,
    disabled: false,
    checked: false,
    scrollTop: 0,
    tabIndex: 0,
    listeners,
    get className() { return [...classes].join(' '); },
    set className(v) {
      classes.clear();
      for (const c of String(v || '').split(/\s+/).filter(Boolean)) classes.add(c);
      onClassChange?.(el);
    },
    classList: {
      add(...cs) { for (const c of cs) classes.add(c); onClassChange?.(el); },
      remove(...cs) { for (const c of cs) classes.delete(c); onClassChange?.(el); },
      toggle(c, on) {
        const next = on === undefined ? !classes.has(c) : !!on;
        if (next) classes.add(c); else classes.delete(c);
        onClassChange?.(el);
        return next;
      },
      contains(c) { return classes.has(c); },
    },
    get childElementCount() { return this.children.filter(c => c.tagName !== '#TEXT').length; },
    get firstElementChild() { return this.children.find(c => c.tagName !== '#TEXT') || null; },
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
      return null;
    },
    removeAttribute(name) {
      attrs.delete(name);
      if (name === 'src') { this.src = ''; this.currentSrc = ''; }
    },
    append(...nodes) {
      for (const n of nodes) {
        if (!n) continue;
        n.parentNode = this;
        this.children.push(n);
      }
    },
    prepend(...nodes) {
      for (const n of nodes.reverse()) {
        if (!n) continue;
        n.parentNode = this;
        this.children.unshift(n);
      }
    },
    replaceChildren(...nodes) {
      for (const old of this.children) old.parentNode = null;
      this.children = [];
      this.append(...nodes);
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatch(type, event = {}) {
      const ev = {
        target: this,
        currentTarget: this,
        defaultPrevented: false,
        propagationStopped: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() { this.propagationStopped = true; },
        ...event,
      };
      for (const fn of listeners.get(type) || []) fn(ev);
      return ev;
    },
    focus() { el.focused = true; },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const found = [];
      const walk = node => {
        for (const child of node.children || []) {
          if (child.tagName === '#TEXT') continue;
          if (matchesSelector(child, sel)) found.push(child);
          walk(child);
        }
      };
      walk(this);
      return found;
    },
    closest(sel) {
      let cur = this;
      while (cur) {
        if (matchesSelector(cur, sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
  };
  return el;
}

function makeHistory(initialUrl, initialState = null) {
  const location = {pathname: '', search: '', hostname: 'example.com'};
  function syncLocation(url) {
    const parsed = new URL(url, 'https://example.com');
    location.pathname = parsed.pathname;
    location.search = parsed.search;
  }
  syncLocation(initialUrl);

  const sim = {
    entries: [{state: initialState ? structuredClone(initialState) : null, url: initialUrl}],
    index: 0,
    pushCalls: 0,
    replaceCalls: 0,
    backCalls: 0,
    exitedWebView: false,
    ignoreBack: false,
    popListeners: [],
    location,
    history: {
      get length() { return sim.entries.length; },
      get state() { return sim.entries[sim.index]?.state ?? null; },
      pushState(state, _title, url) {
        sim.pushCalls++;
        sim.entries = sim.entries.slice(0, sim.index + 1);
        sim.entries.push({state: state == null ? null : structuredClone(state), url: String(url)});
        sim.index = sim.entries.length - 1;
        syncLocation(String(url));
      },
      replaceState(state, _title, url) {
        sim.replaceCalls++;
        sim.entries[sim.index] = {state: state == null ? null : structuredClone(state), url: String(url)};
        syncLocation(String(url));
      },
      back() {
        sim.backCalls++;
        if (sim.ignoreBack) return;
        queueMicrotask(() => {
          if (sim.index <= 0) {
            sim.index = -1;
            sim.exitedWebView = true;
            return;
          }
          sim.index--;
          syncLocation(sim.entries[sim.index].url);
          for (const fn of sim.popListeners) fn({state: sim.history.state});
        });
      },
    },
    forward() {
      queueMicrotask(() => {
        if (sim.index + 1 >= sim.entries.length) return;
        sim.index++;
        syncLocation(sim.entries[sim.index].url);
        for (const fn of sim.popListeners) fn({state: sim.history.state});
      });
    },
    nativeBack() {
      sim.history.back();
    },
  };
  return sim;
}

const flushMicrotasks = async () => {
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
};

function createHarness({
  mobile = true,
  boardBase = '/board',
  initialUrl = '/board/',
  initialState = null,
  tasks = null,
  fetchImpl = null,
  awaitNewSessionImpl = null,
} = {}) {
  const hist = makeHistory(initialUrl, initialState);
  let isMobile = mobile;
  let rafId = 0;
  const rafQueue = new Map();
  let timerId = 0;
  const timers = new Map();
  const docListeners = new Map();
  const controls = new Map();
  const markedRead = [];
  const viewedIntents = [];
  const viewedSyncs = [];
  const refreshCalls = [];

  const getEl = id => {
    if (!controls.has(id)) {
      const onClassChange = id === 'shell' ? shellEl => {
        // Mirror WebKit/Blink: hiding .sidebar via display:none resets #list.scrollTop to 0.
        if (isMobile && shellEl.classList.contains('mobile-detail')) {
          const listEl = controls.get('list');
          if (listEl) listEl.scrollTop = 0;
        }
      } : null;
      const el = makeEl('div', {id, onClassChange});
      if (id === 'lightbox' || id === 'new-task-modal' || id === 'settings-panel' || id === 'folder-trust-wrap') {
        el.hidden = true;
      }
      controls.set(id, el);
    }
    return controls.get(id);
  };

  const list = getEl('list');
  const messages = getEl('messages');
  const shell = getEl('shell');
  // Seed initial loading placeholder exactly like dashboard.html
  list.replaceChildren(Object.assign(makeEl('div'), {className: 'sidebar-empty', textContent: '正在读取任务…'}));
  getEl('settings-toggle').setAttribute('aria-expanded', 'false');
  getEl('lightbox-image');
  getEl('lightbox-close');
  getEl('mobile-back');
  getEl('create-new-task');
  getEl('cancel-new-task');
  getEl('new-task-modal');
  getEl('project-select').value = 'proj-1';
  getEl('folder-trust');
  getEl('new-task-error');
  getEl('prompt');
  getEl('send');
  getEl('photo-picker');
  getEl('model-select');
  getEl('effort-select');
  getEl('followup-state');
  getEl('final-only');
  getEl('list-label');

  const defaultTasks = tasks || [
    {session_id: TASK_A, native_session_id: TASK_A, provider: 'codex', project_name: 'Alpha', project_root: '/work/alpha', title: '任务 A', status: 'completed', unread: true, last_activity_at: 1700000300, created_at: 1700000100},
    {session_id: TASK_B, native_session_id: TASK_B, provider: 'claude', project_name: 'Alpha', project_root: '/work/alpha', title: '任务 B', status: 'completed', unread: false, last_activity_at: 1700000200, created_at: 1700000050},
    {session_id: TASK_C, native_session_id: TASK_C, provider: 'antigravity', project_name: 'Beta', project_root: '/work/beta', title: '任务 C', status: 'running', unread: false, last_activity_at: 1700000100, created_at: 1700000010},
  ];

  const storage = new Map();
  const promptDraftMap = new Map();
  const docBody = makeEl('body');

  const scope = {
    URL, URLSearchParams, Map, Set, Array, Object, Number, String, JSON, Date, Math, Promise, Error, Intl, RegExp,
    structuredClone,
    crypto: {randomUUID: () => 'draft-uuid-1'},
    boardBase,
    location: hist.location,
    history: hist.history,
    list,
    messages,
    $: getEl,
    idPattern: /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/,
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    finalOnlyKey: 'codex-session-board-final-only:',
    localStorage: {
      getItem: k => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: k => storage.delete(k),
    },
    matchMedia: query => ({
      matches: query.includes('max-width:760px') ? isMobile : !isMobile,
    }),
    requestAnimationFrame: fn => {
      const id = ++rafId;
      rafQueue.set(id, fn);
      return id;
    },
    cancelAnimationFrame: id => {
      rafQueue.delete(id);
    },
    setTimeout: (fn, ms) => {
      const id = ++timerId;
      timers.set(id, {fn, ms});
      return id;
    },
    clearTimeout: id => {
      timers.delete(id);
    },
    document: {
      body: docBody,
      createElement: tag => makeEl(tag),
      createTextNode: text => ({tagName: '#TEXT', textContent: String(text), parentNode: null}),
      querySelectorAll: () => [],
      addEventListener: (type, fn) => {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      },
    },
    addEventListener: (type, fn) => {
      if (type === 'popstate') hist.popListeners.push(fn);
    },
    conversationScroller: {reset() {}, beforeRender() {}, afterRender() {}, latest() {}},
    messageNodes: new Map(),
    selectionGeneration: 0,
    tasks: defaultTasks.map(t => ({...t})),
    selected: null,
    draft: null,
    shownRevision: -1,
    renderedCount: 0,
    lastWasProcess: false,
    listSignature: '',
    followup: null,
    busy: false,
    pendingRead: false,
    serverMessages: [],
    quote: null,
    interruptNotice: '',
    optimisticBySession: new Map(),
    pendingPhotos: [],
    finalOnly: false,
    shownStamp: null,
    messagesAbort: null,
    syncFailed: false,
    staleSince: 0,
    fullReload: false,
    chosenModel: '',
    chosenEffort: '',
    settingsSignature: '',
    questionGroups: [],
    questionSignature: '',
    newTaskHost: 'codex',
    newTaskProjects: [{projectId: 'proj-1', rootPath: '/work/alpha', name: 'Alpha'}],
    chosenFolder: () => null,
    promptDrafts: {
      load: k => promptDraftMap.get(k) || '',
      save: (k, v) => { if (v) promptDraftMap.set(k, v); else promptDraftMap.delete(k); },
    },
    empty: text => Object.assign(makeEl('div'), {className: 'detail-empty', textContent: text}),
    hostIcon: provider => {
      const icon = makeEl('span');
      icon.className = 'host-icon';
      const img = makeEl('img');
      img.src = boardBase + '/api/host-icons/' + (provider || 'codex') + '.png';
      icon.append(img);
      return icon;
    },
    assistantLabel: (label) => { label.textContent = '最终回复'; },
    providerName: p => p === 'claude' ? 'Claude' : p === 'antigravity' ? 'Antigravity' : p === 'trae' ? 'TRAE' : 'Codex',
    selectedProvider: () => scope.tasks.find(x => x.session_id === scope.selected)?.provider,
    usageText: () => '',
    hookQueuedProvider: p => p === 'claude' || p === 'antigravity',
    antigravityUsesCli: () => false,
    renderAntigravityTransportControl() {},
    syncSettingChips() {},
    clearPendingPhotos() { scope.pendingPhotos = []; },
    renderPendingPhotos() {},
    schedulePromptResize() {},
    renderQuestions() {},
    showTask() {},
    showCachedConversation: () => Promise.resolve(),
    refreshMessages() {},
    refreshFollowup() {},
    refreshQuestions() {},
    refreshConfirmation() {},
    setSelectedViewIntent(id, opts) { viewedIntents.push({id, explicit:!!opts?.explicit}); },
    syncSelectedViewedState() { viewedSyncs.push(scope.selected); },
    markRead(id) {
      markedRead.push(id);
      const t = scope.tasks.find(x => x.session_id === id);
      if (t) t.unread = false;
    },
    async refresh() {
      refreshCalls.push(Date.now());
    },
    async awaitNewSession(data) {
      if (awaitNewSessionImpl) return awaitNewSessionImpl(data);
    },
    openNewTask() {},
    setArchived() {},
    setProjectArchived() {},
    copyText: async () => true,
    async fetch(url, options = {}) {
      if (fetchImpl) return fetchImpl(url, options);
      if (url === '/api/threads') {
        return {ok: true, status: 200, text: async () => JSON.stringify({threadId: TASK_NEW, pending: false})};
      }
      if (url.startsWith('/api/projects')) {
        return {ok: true, status: 200, text: async () => JSON.stringify({projects: [{projectId: 'proj-1', rootPath: '/work/alpha', name: 'Alpha'}]})};
      }
      return {ok: true, status: 200, text: async () => JSON.stringify({claudeTrusted: true})};
    },
  };

  vm.createContext(scope);
  vm.runInContext(navSlices, scope);
  // Wire the #mobile-back, popstate, and initial boot exactly as web/src/legacy/boot.js does.
  vm.runInContext(`
    $('mobile-back').addEventListener('click', navigateBackToList);
    addEventListener('popstate', handlePopState);
    initNavigation();
  `, scope);

  return {
    scope,
    hist,
    controls,
    list,
    messages,
    shell,
    markedRead,
    viewedIntents,
    viewedSyncs,
    refreshCalls,
    docListeners,
    setMobile(v) { isMobile = v; },
    flushFrames() {
      const pending = [...rafQueue.entries()];
      rafQueue.clear();
      for (const [, fn] of pending) fn();
    },
    flushTimers(msFilter = null) {
      const pending = [...timers.entries()];
      for (const [id, entry] of pending) {
        if (msFilter !== null && entry.ms !== msFilter) continue;
        timers.delete(id);
        entry.fn();
      }
    },
    dispatchDocClick(target, extra = {}) {
      const ev = {
        target,
        metaKey: false,
        ctrlKey: false,
        shiftKey: false,
        altKey: false,
        defaultPrevented: false,
        propagationStopped: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() { this.propagationStopped = true; },
        ...extra,
      };
      for (const fn of docListeners.get('click') || []) fn(ev);
      return ev;
    },
  };
}

test('Mobile multi-task browse loop maintains a strict 2-level [List] <-> [List, Detail] stack', async () => {
  const h = createHarness({mobile: true, initialUrl: '/board/'});
  assert.equal(h.hist.entries.length, 1);
  assert.equal(h.hist.index, 0);
  assert.deepEqual(h.hist.history.state, {sbNav: 'list'});
  assert.equal(h.shell.classList.contains('mobile-detail'), false);

  // Tap Task A from rendered task row
  const rowA = h.list.querySelectorAll('a.task').find(a => a.href.includes(TASK_A));
  assert.ok(rowA, 'Task A row must be rendered');
  rowA.dispatch('click');
  assert.equal(h.hist.entries.length, 2);
  assert.equal(h.hist.index, 1);
  assert.deepEqual(h.hist.history.state, {sbNav: 'detail', fromList: true, taskId: TASK_A});
  assert.equal(h.hist.location.pathname + h.hist.location.search, `/board/?task=${TASK_A}`);
  assert.equal(h.shell.classList.contains('mobile-detail'), true);
  assert.equal(vm.runInContext('selected', h.scope), TASK_A);

  // Tap ‹ 任务 -> pops back to index 0
  h.controls.get('mobile-back').dispatch('click');
  await flushMicrotasks();
  assert.equal(h.hist.index, 0);
  assert.equal(h.hist.location.pathname + h.hist.location.search, '/board/');
  assert.equal(vm.runInContext('selected', h.scope), null);
  assert.equal(h.shell.classList.contains('mobile-detail'), false);

  // Tap Task B -> replaces forward slot so stack stays length 2 (NOT 4!)
  const rowB = h.list.querySelectorAll('a.task').find(a => a.href.includes(TASK_B));
  rowB.dispatch('click');
  assert.equal(h.hist.entries.length, 2, 'switching tasks after back must keep 2-level stack');
  assert.equal(h.hist.index, 1);
  assert.deepEqual(h.hist.history.state, {sbNav: 'detail', fromList: true, taskId: TASK_B});

  // Native iOS/Android swipe Back -> returns to List
  h.hist.nativeBack();
  await flushMicrotasks();
  assert.equal(h.hist.index, 0);
  assert.equal(h.shell.classList.contains('mobile-detail'), false);
  assert.equal(vm.runInContext('selected', h.scope), null);

  // Tap Task C -> still length 2, index 1
  const rowC = h.list.querySelectorAll('a.task').find(a => a.href.includes(TASK_C));
  rowC.dispatch('click');
  assert.equal(h.hist.entries.length, 2);
  assert.equal(h.hist.index, 1);
  assert.equal(h.hist.history.state.taskId, TASK_C);
  assert.equal(h.hist.exitedWebView, false);
});

test('Double-tapping ‹ 任务 only pops once and broken WebView falls back after 250ms', async () => {
  // Part A: Double-tap guard
  const h = createHarness({mobile: true, initialUrl: '/board/'});
  h.scope.navigateToTask(TASK_A, true);
  assert.equal(h.hist.entries.length, 2);
  assert.equal(h.hist.index, 1);

  h.controls.get('mobile-back').dispatch('click');
  h.controls.get('mobile-back').dispatch('click');
  assert.equal(h.hist.backCalls, 1, 'double-tap must only call history.back() once');
  await flushMicrotasks();
  assert.equal(h.hist.index, 0);
  assert.equal(h.hist.exitedWebView, false, 'double-tap must never pop past root and exit WebView');
  assert.equal(vm.runInContext('selected', h.scope), null);

  // Part B: 250ms fallback when WebView ignores history.back()
  const h2 = createHarness({mobile: true, initialUrl: '/board/'});
  h2.hist.ignoreBack = true;
  h2.scope.navigateToTask(TASK_A, true);
  assert.equal(h2.shell.classList.contains('mobile-detail'), true);

  h2.controls.get('mobile-back').dispatch('click');
  assert.equal(h2.hist.backCalls, 1);
  assert.equal(vm.runInContext('backPending', h2.scope), true);
  assert.equal(vm.runInContext('selected', h2.scope), TASK_A);

  h2.flushTimers(250);
  assert.equal(vm.runInContext('backPending', h2.scope), false);
  assert.equal(vm.runInContext('selected', h2.scope), null);
  assert.equal(h2.shell.classList.contains('mobile-detail'), false);
  assert.deepEqual(h2.hist.history.state, {sbNav: 'list'});
  assert.equal(h2.hist.location.pathname + h2.hist.location.search, '/board/');
});

test('Direct deep link (/?task=<uuid>) seeds [List, Detail] so native back returns to list without exiting WebView', async () => {
  const h = createHarness({mobile: true, initialUrl: `/board/?task=${TASK_A}`});
  assert.equal(h.hist.entries.length, 2, 'mobile deep link must seed a synthetic List base beneath Detail');
  assert.equal(h.hist.index, 1);
  assert.deepEqual(h.hist.entries[0].state, {sbNav: 'list', syntheticBase: true});
  assert.equal(h.hist.entries[0].url, '/board/');
  assert.deepEqual(h.hist.history.state, {sbNav: 'detail', fromList: true, taskId: TASK_A});
  assert.equal(vm.runInContext('selected', h.scope), TASK_A);
  assert.equal(h.shell.classList.contains('mobile-detail'), true);

  // Jumping to another task while in a deep-linked detail replaces index 1 and keeps fromList: true
  h.scope.navigateToTask(TASK_B, true);
  assert.equal(h.hist.entries.length, 2);
  assert.equal(h.hist.index, 1);
  assert.deepEqual(h.hist.history.state, {sbNav: 'detail', fromList: true, taskId: TASK_B});

  // Pressing Feishu/browser native Back returns cleanly to Session List without exiting WebView
  h.hist.nativeBack();
  await flushMicrotasks();
  assert.equal(h.hist.exitedWebView, false);
  assert.equal(h.hist.entries.length, 2);
  assert.equal(h.hist.index, 0);
  assert.equal(h.hist.location.pathname + h.hist.location.search, '/board/');
  assert.equal(vm.runInContext('selected', h.scope), null);
  assert.equal(h.shell.classList.contains('mobile-detail'), false);

  // Subsequent tap from the List pushes [List, Detail] normally with fromList: true
  h.scope.navigateToTask(TASK_C, true);
  assert.equal(h.hist.entries.length, 2);
  assert.equal(h.hist.index, 1);
  assert.deepEqual(h.hist.history.state, {sbNav: 'detail', fromList: true, taskId: TASK_C});
  const backsBefore = h.hist.backCalls;
  h.controls.get('mobile-back').dispatch('click');
  await flushMicrotasks();
  assert.equal(h.hist.backCalls, backsBefore + 1);
  assert.equal(h.hist.index, 0);
});

test('in-page mobile close button is removed because Feishu native header provides < and ×', () => {
  const fs = require('node:fs');
  const path = require('node:path');
  const repoRoot = path.resolve(__dirname, '..');
  const html = fs.readFileSync(path.join(repoRoot, 'web', 'src', 'index.html'), 'utf8');
  assert.doesNotMatch(html, /id="mobile-back"/, 'in-page mobile × button must be removed');
  const bootJs = fs.readFileSync(path.join(repoRoot, 'web', 'src', 'legacy', 'boot.js'), 'utf8');
  assert.doesNotMatch(bootJs, /mobile-back/, 'boot.js must not bind removed #mobile-back');
  const mobileCss = fs.readFileSync(path.join(repoRoot, 'web', 'src', 'styles', 'mobile.css'), 'utf8');
  assert.doesNotMatch(mobileCss, /\.mobile-back\b/, 'mobile.css must not render .mobile-back');
});

test('Draft flows (.project-new, #create-new-task, sendDraft, and stale forward) maintain clean 2-level stack', async () => {
  const h = createHarness({mobile: true, initialUrl: '/board/'});

  // Part A: .project-new in project list mode pushes [List, Draft]
  h.scope.setListMode('project');
  const projectNewBtn = h.list.querySelector('button.project-new');
  assert.ok(projectNewBtn, 'project-new button must be rendered in project mode');
  projectNewBtn.dispatch('click');

  assert.equal(h.hist.entries.length, 2);
  assert.equal(h.hist.index, 1);
  assert.deepEqual(h.hist.history.state, {sbNav: 'detail', fromList: true, draft: true});
  assert.ok(vm.runInContext('draft', h.scope), 'draft must be active');
  assert.equal(vm.runInContext('draft.host', h.scope), 'team', 'project-new must default to multi-agent team mode');
  assert.equal(h.shell.classList.contains('mobile-detail'), true);

  // ‹ 任务 pops straight back to [List] and ends draft
  h.controls.get('mobile-back').dispatch('click');
  await flushMicrotasks();
  assert.equal(h.hist.index, 0);
  assert.equal(vm.runInContext('draft', h.scope), null);
  assert.equal(h.shell.classList.contains('mobile-detail'), false);

  // Swiping Forward onto the stale Draft entry normalizes to List instead of ghosting Detail
  h.hist.forward();
  await flushMicrotasks();
  assert.deepEqual(h.hist.history.state, {sbNav: 'list'});
  assert.equal(vm.runInContext('draft', h.scope), null);
  assert.equal(h.shell.classList.contains('mobile-detail'), false);

  // Return to index 0, then open Draft via #create-new-task modal button and send it
  h.hist.nativeBack();
  await flushMicrotasks();
  assert.equal(h.hist.index, 0);

  h.controls.get('new-task-modal').hidden = false;
  h.controls.get('create-new-task').dispatch('click');
  assert.equal(h.controls.get('new-task-modal').hidden, true);
  assert.equal(h.hist.entries.length, 2);
  assert.equal(h.hist.index, 1);
  assert.deepEqual(h.hist.history.state, {sbNav: 'detail', fromList: true, draft: true});

  h.controls.get('prompt').value = '帮我检查一下页面导航';
  await h.scope.sendDraft();
  assert.equal(h.hist.entries.length, 2, 'sendDraft must replace [List, Draft] in-place instead of pushing a 3rd entry');
  assert.equal(h.hist.index, 1);
  assert.deepEqual(h.hist.history.state, {sbNav: 'detail', fromList: true, taskId: TASK_NEW});
  assert.equal(h.hist.location.pathname + h.hist.location.search, `/board/?task=${TASK_NEW}`);
  assert.equal(vm.runInContext('draft', h.scope), null);
  assert.equal(vm.runInContext('selected', h.scope), TASK_NEW);

  // One Back returns straight to List (never revisiting the dead Draft)
  h.controls.get('mobile-back').dispatch('click');
  await flushMicrotasks();
  assert.equal(h.hist.index, 0);
  assert.equal(vm.runInContext('selected', h.scope), null);
  assert.equal(h.shell.classList.contains('mobile-detail'), false);

  // Part B: If user navigates back while sendDraft is awaiting session start, do not hijack navigation
  let releaseLaunch, markLaunchStarted;
  const launchStarted = new Promise(resolve => { markLaunchStarted = resolve; });
  const hAbort = createHarness({
    mobile: true,
    initialUrl: '/board/',
    awaitNewSessionImpl: () => {
      markLaunchStarted();
      return new Promise(resolve => { releaseLaunch = resolve; });
    },
  });
  hAbort.controls.get('create-new-task').dispatch('click');
  hAbort.controls.get('prompt').value = '后台启动的任务';
  const sendPromise = hAbort.scope.sendDraft();
  await launchStarted;
  hAbort.controls.get('mobile-back').dispatch('click');
  await flushMicrotasks();
  assert.equal(hAbort.hist.index, 0);
  assert.equal(vm.runInContext('draft', hAbort.scope), null);
  releaseLaunch();
  await sendPromise;
  assert.equal(hAbort.hist.index, 0, 'aborted draft must not hijack user back into detail');
  assert.equal(vm.runInContext('selected', hAbort.scope), null);
});

test('In-detail jumps (conv-ref, moved-link, same-task tap) and Desktop sidebar switching use replaceState', async () => {
  const h = createHarness({mobile: true, initialUrl: '/board/'});
  h.scope.navigateToTask(TASK_A, true);
  assert.equal(h.hist.entries.length, 2);
  assert.equal(h.hist.index, 1);
  const pushesAfterFirst = h.hist.pushCalls;

  // conv-ref jump inside markdown -> replaceState keeping fromList: true
  const mdEl = makeEl('div');
  const convAnchor = makeEl('a');
  convAnchor.setAttribute('data-conv-id', TASK_B);
  mdEl.append(convAnchor);
  h.scope.marked = {parse: () => ''};
  h.scope.DOMPurify = {
    addHook() {},
    removeHook() {},
    sanitize() { return ''; },
  };
  h.scope.renderMarkdown(mdEl, '');
  convAnchor.dispatch('click');
  assert.equal(h.hist.pushCalls, pushesAfterFirst, 'conv-ref must use replaceState, not pushState');
  assert.equal(h.hist.entries.length, 2);
  assert.equal(h.hist.index, 1);
  assert.deepEqual(h.hist.history.state, {sbNav: 'detail', fromList: true, taskId: TASK_B});
  assert.equal(vm.runInContext('selected', h.scope), TASK_B);

  // moved-link jump on optimistic message -> replaceState keeping fromList: true
  const optNode = h.scope.optimisticNode({
    sessionId: TASK_B, requestId: 'req-1', text: '继续', state: 'moved', movedTo: TASK_C,
  });
  const movedLink = optNode.querySelector('.moved-link');
  assert.ok(movedLink);
  movedLink.dispatch('click');
  assert.equal(h.hist.pushCalls, pushesAfterFirst, 'moved-link must use replaceState, not pushState');
  assert.equal(h.hist.entries.length, 2);
  assert.equal(h.hist.index, 1);
  assert.deepEqual(h.hist.history.state, {sbNav: 'detail', fromList: true, taskId: TASK_C});

  // Re-tapping the already selected task neither pushes history nor resets selectionGeneration
  const genBefore = vm.runInContext('selectionGeneration', h.scope);
  h.scope.tasks.find(t => t.session_id === TASK_C).status = 'completed';
  h.scope.tasks.find(t => t.session_id === TASK_C).unread = true;
  const viewsBefore = h.viewedSyncs.length;
  h.scope.navigateToTask(TASK_C, true);
  assert.equal(h.hist.pushCalls, pushesAfterFirst);
  assert.equal(vm.runInContext('selectionGeneration', h.scope), genBefore);
  assert.deepEqual(h.markedRead, [], 'opening detail never performs manual read');
  assert.equal(h.scope.tasks.find(t => t.session_id === TASK_C).unread, true);
  assert.deepEqual(h.viewedIntents.at(-1), {id:TASK_C, explicit:true});
  assert.ok(h.viewedSyncs.length > viewsBefore);
  assert.equal(h.viewedSyncs.at(-1), TASK_C);

  // One back pops straight to List
  h.controls.get('mobile-back').dispatch('click');
  await flushMicrotasks();
  assert.equal(h.hist.index, 0);

  // Desktop split-pane switching never pushes history
  const desk = createHarness({mobile: false, initialUrl: '/board/'});
  desk.scope.navigateToTask(TASK_A, true);
  desk.scope.navigateToTask(TASK_B, true);
  desk.scope.navigateToDraft({host: 'codex', root: '/work/alpha', name: 'Alpha'});
  desk.scope.navigateToTask(TASK_C, true);
  assert.equal(desk.hist.pushCalls, 0, 'Desktop split-pane must never accumulate pushState stack');
  assert.equal(desk.hist.entries.length, 1);
  assert.equal(desk.hist.index, 0);
  assert.equal(desk.hist.location.pathname + desk.hist.location.search, `/board/?task=${TASK_C}`);
});

test('Task List scrollTop is preserved across Mobile task switch, background renderList, Draft, and Desktop', async () => {
  const h = createHarness({mobile: true, initialUrl: '/board/'});
  // Scroll list to 420 while on List
  h.list.scrollTop = 420;
  h.list.dispatch('scroll');
  assert.equal(vm.runInContext('savedListScrollTop', h.scope), 420);

  // Enter Task A -> simulator resets h.list.scrollTop to 0 when mobile-detail hides sidebar
  h.scope.navigateToTask(TASK_A, true);
  assert.equal(h.list.scrollTop, 0, 'test harness emulates WebKit resetting scrollTop under display:none');
  assert.equal(vm.runInContext('savedListScrollTop', h.scope), 420);

  // Background poll updates a task and re-renders hidden list
  h.scope.tasks[1].unread = true;
  h.scope.renderList();
  assert.equal(vm.runInContext('savedListScrollTop', h.scope), 420);

  // Jump in-detail to Task B
  h.scope.navigateToTask(TASK_B, true);
  assert.equal(vm.runInContext('savedListScrollTop', h.scope), 420);

  // Return to List -> scrollTop restored immediately and survives post-layout rAF even if WebKit zeroed it
  h.controls.get('mobile-back').dispatch('click');
  await flushMicrotasks();
  assert.equal(h.list.scrollTop, 420, 'scrollTop must be restored immediately on return to List');
  // Simulate WebKit briefly firing a 0-scroll before first paint frame
  h.list.scrollTop = 0;
  h.list.dispatch('scroll');
  h.flushFrames();
  assert.equal(h.list.scrollTop, 420, 'rAF restore must recover scrollTop after .sidebar becomes display:flex');

  // Open Draft from scrolled list and return -> still 420
  h.scope.navigateToDraft({host: 'codex', root: '/work/alpha', name: 'Alpha'});
  assert.equal(h.list.scrollTop, 0);
  h.controls.get('mobile-back').dispatch('click');
  await flushMicrotasks();
  h.flushFrames();
  assert.equal(h.list.scrollTop, 420);

  // Desktop split-pane preserves sidebar scrollTop across task switch and background renderList
  const desk = createHarness({mobile: false, initialUrl: '/board/'});
  desk.list.scrollTop = 310;
  desk.list.dispatch('scroll');
  desk.scope.navigateToTask(TASK_A, true);
  assert.equal(desk.list.scrollTop, 310);
  desk.scope.tasks[0].title = '任务 A 更新';
  desk.scope.renderList();
  assert.equal(desk.list.scrollTop, 310);
});

test('Attachment caption click opens lightbox without WebView navigation, and popstate/back close all overlays', async () => {
  const h = createHarness({mobile: true, initialUrl: '/board/'});
  h.scope.navigateToTask(TASK_A, true);

  // Render an actual message attachment inside #messages
  const msg = h.scope.messageNode({
    role: 'user',
    text: '截图如下',
    images: [{url: `/api/sessions/${TASK_A}/uploads/pic.png`, alt: '图片 1'}],
  });
  h.messages.replaceChildren(msg);

  const link = h.messages.querySelector('a.attachment');
  const caption = link.children.find(c => c.tagName === 'SPAN');
  assert.ok(link && caption, 'attachment link and span caption must exist');

  // Clicking the <span> caption opens lightbox (pushing sbLightbox entry) and blocks target=_blank navigation
  const genBeforeLightbox = vm.runInContext('selectionGeneration', h.scope);
  const capEv = h.dispatchDocClick(caption);
  assert.equal(capEv.defaultPrevented, true, 'caption tap must prevent <a target="_blank"> navigation');
  assert.equal(capEv.propagationStopped, true);
  assert.equal(h.controls.get('lightbox').hidden, false);
  assert.equal(h.controls.get('lightbox-image').src, `/board/api/sessions/${TASK_A}/uploads/pic.png`);
  assert.equal(h.controls.get('lightbox-image').alt, '图片 1');
  assert.equal(h.hist.index, 2, 'opening lightbox in task pushes a 3rd history layer');
  assert.equal(h.hist.history.state.sbLightbox, true);

  // Native swipe Back closes ONLY the lightbox without leaving Task A or resetting conversation
  h.hist.nativeBack();
  await flushMicrotasks();
  assert.equal(h.controls.get('lightbox').hidden, true, 'swipe Back must close lightbox');
  assert.equal(h.hist.index, 1, 'swipe Back from lightbox must stay on Detail (active stack depth 2)');
  assert.equal(h.hist.history.state.sbLightbox, undefined);
  assert.equal(vm.runInContext('selected', h.scope), TASK_A, 'swipe Back from lightbox must not return to List');
  assert.equal(h.shell.classList.contains('mobile-detail'), true);
  assert.equal(vm.runInContext('selectionGeneration', h.scope), genBeforeLightbox, 'popstate on same task must not reset conversation');

  // Re-open lightbox and tap × (#lightbox-close) -> closes lightbox & pops stack depth back to 2 (index 1)
  h.dispatchDocClick(caption);
  assert.equal(h.controls.get('lightbox').hidden, false);
  assert.equal(h.hist.index, 2);
  h.controls.get('lightbox-close').dispatch('click');
  assert.equal(h.controls.get('lightbox').hidden, true, '× closes lightbox immediately');
  await flushMicrotasks();
  assert.equal(h.hist.index, 1, 'closing lightbox via × must restore active stack depth to 2');
  assert.equal(h.hist.history.state.sbLightbox, undefined);
  assert.equal(vm.runInContext('selected', h.scope), TASK_A);
  assert.equal(vm.runInContext('selectionGeneration', h.scope), genBeforeLightbox);

  // Swiping Forward onto stale lightbox entry strips sbLightbox and keeps conversation intact
  h.hist.forward();
  await flushMicrotasks();
  assert.equal(h.controls.get('lightbox').hidden, true);
  assert.equal(h.hist.history.state.sbLightbox, undefined);
  assert.equal(vm.runInContext('selectionGeneration', h.scope), genBeforeLightbox);
  h.hist.nativeBack();
  await flushMicrotasks();
  assert.equal(h.hist.index, 1);

  // Cmd+Click on caption leaves default browser open-in-new-tab untouched
  const modEv = h.dispatchDocClick(caption, {metaKey: true});
  assert.equal(modEv.defaultPrevented, false);
  assert.equal(h.controls.get('lightbox').hidden, true);

  // Host icon images inside #messages must NOT open lightbox
  const assistantMsg = h.scope.messageNode({role: 'assistant', phase: 'final_answer', text: '完成'});
  const hostImg = makeEl('img');
  hostImg.src = '/board/api/host-icons/codex.png';
  const iconWrap = makeEl('span');
  iconWrap.className = 'host-icon';
  iconWrap.append(hostImg);
  assistantMsg.append(iconWrap);
  h.messages.append(assistantMsg);
  const iconEv = h.dispatchDocClick(hostImg);
  assert.equal(iconEv.defaultPrevented, false);
  assert.equal(h.controls.get('lightbox').hidden, true);

  // Open non-lightbox overlays (#new-task-modal & #settings-panel), then trigger native popstate -> back to List with overlays closed
  h.controls.get('new-task-modal').hidden = false;
  h.controls.get('settings-panel').hidden = false;
  h.controls.get('settings-toggle').setAttribute('aria-expanded', 'true');

  h.hist.nativeBack();
  await flushMicrotasks();
  assert.equal(h.hist.index, 0);
  assert.equal(h.controls.get('new-task-modal').hidden, true, 'popstate must close new-task-modal');
  assert.equal(h.controls.get('settings-panel').hidden, true, 'popstate must close settings-panel');
  assert.equal(h.controls.get('settings-toggle').getAttribute('aria-expanded'), 'false');

  // After returning to List, tapping Task B truncates stale lightbox slot so entries.length === 2
  h.scope.navigateToTask(TASK_B, true);
  assert.equal(h.hist.entries.length, 2);
  assert.equal(h.hist.index, 1);

  // If lightbox is somehow open when navigateBackToList() is invoked, closeLightbox(true) prevents duplicate history.back()
  h.scope.openLightbox('/board/pic2.png', '图片 2');
  assert.equal(h.hist.index, 2);
  const backsBefore = h.hist.backCalls;
  h.controls.get('mobile-back').dispatch('click');
  assert.equal(h.controls.get('lightbox').hidden, true);
  assert.equal(h.hist.backCalls, backsBefore + 1, 'navigateBackToList must not trigger recursive history.back() via closeLightbox');
  await flushMicrotasks();
  assert.equal(h.hist.index, 1);

  // Opening #new-task-modal & #settings-panel in detail and tapping #mobile-back closes them immediately and returns to List
  h.controls.get('new-task-modal').hidden = false;
  h.controls.get('settings-panel').hidden = false;
  h.controls.get('settings-toggle').setAttribute('aria-expanded', 'true');
  h.controls.get('mobile-back').dispatch('click');
  assert.equal(h.controls.get('new-task-modal').hidden, true, 'mobile-back must close new-task-modal immediately');
  assert.equal(h.controls.get('settings-panel').hidden, true, 'mobile-back must close settings-panel immediately');
  assert.equal(h.controls.get('settings-toggle').getAttribute('aria-expanded'), 'false');
  await flushMicrotasks();
  assert.equal(h.hist.index, 0);

  // Opening lightbox in a Draft must NOT push a sbLightbox history entry
  h.scope.navigateToDraft({host: 'codex', root: '/work/alpha', name: 'Alpha'});
  assert.equal(h.hist.entries.length, 2);
  assert.equal(h.hist.index, 1);
  h.scope.openLightbox('blob:draft-photo', '草稿图片');
  assert.equal(h.hist.entries.length, 2, 'lightbox during draft must not push extra history entry');
  assert.equal(h.hist.index, 1);
  assert.equal(h.hist.history.state.sbLightbox, undefined);
  const draftBacksBefore = h.hist.backCalls;
  h.controls.get('lightbox-close').dispatch('click');
  assert.equal(h.controls.get('lightbox').hidden, true);
  assert.equal(h.hist.backCalls, draftBacksBefore, 'closing draft lightbox must not pop Draft off the history stack');
});
