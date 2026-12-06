'use strict';

const assert = require('node:assert/strict');
const {test} = require('node:test');
const vm = require('node:vm');
const {legacy} = require('./harness/frontend.cjs');

function element(tagName) {
  const listeners = new Map();
  const attributes = new Map();
  return {
    tagName,
    className: '',
    dataset: {},
    children: [],
    value: '',
    get textContent() { return this.children.map(child => child.textContent).join(''); },
    set textContent(value) { this.children = [{textContent: String(value)}]; },
    get classList() {
      const classes = () => this.className.split(/\s+/).filter(Boolean);
      return {
        contains: name => classes().includes(name),
        add: name => { this.className = [...new Set([...classes(), name])].join(' '); },
        remove: name => { this.className = classes().filter(item => item !== name).join(' '); },
        toggle: (name, on) => { this.classList[on ? 'add' : 'remove'](name); },
      };
    },
    setAttribute(name, value) { attributes.set(name, String(value)); },
    getAttribute(name) { return attributes.get(name); },
    append(...nodes) { this.children.push(...nodes); },
    prepend(...nodes) { this.children.unshift(...nodes); },
    insertBefore(node, reference) {
      if (reference === null) this.append(node);
      else this.children.splice(this.children.indexOf(reference), 0, node);
    },
    replaceChildren(...nodes) { this.children = nodes; },
    querySelectorAll(selector) {
      const [tag, className] = selector.split('.');
      const matches = child => child.tagName
        && (!tag || child.tagName === tag)
        && (!className || child.classList.contains(className));
      return this.children.flatMap(child => [
        ...(matches(child) ? [child] : []),
        ...(child.querySelectorAll?.(selector) || []),
      ]);
    },
    querySelector(selector) { return this.querySelectorAll(selector)[0]; },
    addEventListener(type, fn) { listeners.set(type, fn); },
    dispatch(type, event) { listeners.get(type)?.(event); },
  };
}

const task = (session_id, title, updated_at, extra = {}) => ({
  session_id, title, updated_at, status: 'completed', ...extra,
});
const hit = (session_id, snippet, match_count = 1) => ({
  session_id, snippet, match_count, role: 'assistant', timestamp: '2026-12-05T02:00:00Z',
});

function harness(tasks, {guest = false, mobile = false} = {}) {
  const requests = [];
  const timers = new Map();
  const elements = new Map(['shell', 'task-search', 'task-search-clear', 'task-search-cancel', 'task-search-toggle', 'sidebar-search']
    .map(id => [id, element('div')]));
  const list = element('nav');
  const input = elements.get('task-search');
  const sidebar = element('aside');
  const searchWrap = elements.get('sidebar-search');
  searchWrap.hidden = true;
  searchWrap.closest = selector => selector === '.sidebar' ? sidebar : null;
  const media = {matches: mobile};
  let mediaChange;
  media.addEventListener = (type, fn) => { if (type === 'change') mediaChange = fn; };
  const windowListeners = new Map();
  const switchListeners = [];
  let computer = 'local';
  let now = 0;
  let timerId = 0;
  const scope = vm.createContext({
    AbortController,
    setTimeout(fn, delay) {
      const id = ++timerId;
      timers.set(id, {fn, at: now + delay});
      return id;
    },
    clearTimeout: id => timers.delete(id),
    Tatai: {
      computers: {
        activeId: () => computer,
        subscribeSwitch: fn => switchListeners.push(fn),
      },
      net: {
        // Keep late responses deliverable even after cancellation to exercise the sequence guard.
        request: (path, {signal}) => new Promise(resolve => {
          requests.push({
            path, signal, computer,
            reply(matches, status = 200) {
              resolve({ok: status === 200, status, text: async () => JSON.stringify({matches})});
            },
          });
        }),
      },
    },
    document: {
      createElement: element,
      createTextNode: textContent => ({nodeType: 3, textContent}),
      querySelectorAll: () => [],
    },
    $: id => elements.get(id),
    boardBase: '',
    boardPath: path => path,
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    addEventListener: (type, fn) => windowListeners.set(type, fn),
    anyModalOpen: () => false,
    hostIcon: () => element('span'),
    matchMedia: () => media,
    isShareGuest: () => guest,
    tasks, list, listSignature: '', selected: null,
  });
  vm.runInContext(legacy('fetch.js', 'api.js', 'task-row.js', 'task-list.js', 'worktree.js', 'ui-polish-bindings.js'), scope);
  return {
    scope, requests, list, elements, sidebar,
    mediaChange(matches) { media.matches = matches; mediaChange(); },
    pressEscape() { windowListeners.get('keydown')({key: 'Escape', preventDefault() {}}); },
    advance(ms) {
      now += ms;
      for (const [id, {fn, at}] of timers) {
        if (at > now) continue;
        timers.delete(id);
        fn();
      }
    },
    search(query) {
      input.value = query;
      input.dispatch('input');
    },
    clear() { elements.get('task-search-clear').dispatch('click'); },
    switchComputer(id, nextTasks) {
      const prevId = computer;
      computer = id;
      for (const fn of switchListeners) fn({id, prevId});
      scope.tasks = nextTasks;
      scope.renderList();
    },
    rows: () => list.querySelectorAll('.task-swipe').map(row => row.dataset.sessionId),
  };
}

const settle = () => new Promise(resolve => setImmediate(resolve));

test('debounces message-only search and renders safe, case-insensitive literal highlights', async () => {
  const h = harness([task('body', 'Release notes', 10), task('other', 'Planning', 20)]);
  const unsafeText = '<img src=x onerror=alert(1)>';
  const snippet = '记录里有 A+B、aab 和 命中 ' + unsafeText;
  h.search('  a+b 命中  ');
  assert.deepEqual(h.rows(), []);
  const pending = h.list.querySelector('.sidebar-empty');
  assert.equal(pending.textContent, '正在搜索消息内容…');
  assert.equal(pending.getAttribute('role'), 'status');
  h.advance(219);
  assert.equal(h.requests.length, 0);
  h.advance(1);
  assert.equal(h.requests[0].path, '/api/sessions/search?q=a%2Bb%20%E5%91%BD%E4%B8%AD&limit=50&include_archived=0');
  h.requests[0].reply([hit('body', snippet, 3)]);
  await settle();

  assert.deepEqual(h.rows(), ['body']);
  const row = h.list.querySelector('a.task');
  assert.equal(row.querySelector('.task-worktree-row'), undefined);
  const preview = row.querySelector('.task-search-snippet');
  assert.equal(row.children[row.children.indexOf(preview) - 1].className, 'task-bottom');
  assert.equal(preview.querySelector('.task-search-hit-tag').textContent, '消息 · 3 处');
  assert.deepEqual(preview.querySelectorAll('mark.task-search-mark').map(node => node.textContent), ['A+B', '命中']);
  assert.equal(preview.textContent, '消息 · 3 处 ' + snippet);
  assert.ok(preview.children.some(node => node.nodeType === 3 && node.textContent.includes(unsafeText)));
  assert.equal(preview.querySelector('img'), undefined);
  for (const node of [preview, ...preview.children.filter(child => child.tagName)]) {
    assert.equal(node.innerHTML, undefined);
    assert.equal(node.getAttribute('style'), undefined);
    assert.equal(node.style, undefined);
  }
});

test('mobile search stays open on blur and cancel clears pending search and restores the toolbar', async () => {
  const h = harness([task('a', 'Notes', 10)], {mobile: true});
  const input = h.elements.get('task-search');
  const toggle = h.elements.get('task-search-toggle');
  const wrap = h.elements.get('sidebar-search');
  assert.equal(input.placeholder, '搜索会话、内容或项目');
  toggle.dispatch('click');
  assert.equal(wrap.hidden, false);
  assert.equal(h.sidebar.classList.contains('is-search-open'), true);
  assert.equal(toggle.getAttribute('aria-expanded'), 'true');

  input.dispatch('blur');
  h.advance(140);
  assert.equal(wrap.hidden, false);
  h.search('needle');
  h.advance(220);
  h.elements.get('task-search-cancel').dispatch('click');
  assert.equal(wrap.hidden, true);
  assert.equal(h.sidebar.classList.contains('is-search-open'), false);
  assert.equal(toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(input.value, '');
  assert.equal(h.elements.get('task-search-clear').hidden, true);
  assert.equal(h.requests[0].signal.aborted, true);
  h.requests[0].reply([hit('a', 'needle')]);
  await settle();
  assert.deepEqual(h.rows(), ['a']);
  assert.equal(h.list.querySelector('.task-search-snippet'), undefined);

  toggle.dispatch('click');
  h.search('Notes');
  input.dispatch('blur');
  h.pressEscape();
  assert.equal(wrap.hidden, true);
  assert.equal(input.value, '');
});

test('desktop keeps the shortcut hint and closes empty search on blur', () => {
  const h = harness([], {mobile: true});
  const input = h.elements.get('task-search');
  const wrap = h.elements.get('sidebar-search');
  h.mediaChange(false);
  assert.equal(input.placeholder, '搜索标题、消息内容、项目或 ID（/）');
  h.elements.get('task-search-toggle').dispatch('click');
  input.dispatch('blur');
  h.advance(139);
  assert.equal(wrap.hidden, false);
  h.advance(1);
  assert.equal(wrap.hidden, true);
  assert.equal(h.sidebar.classList.contains('is-search-open'), false);
});

test('places Worktree information below session metadata and above message snippets', async () => {
  const branch = 'tower/a-long-branch-name-for-an-isolated-session';
  const h = harness([
    task('managed', 'Isolated', 30, {worktree: {branch_name: branch, managed_by_tower: true, status: 'active'}}),
    task('waiting', 'Queued', 20, {worktree_wait: {status: 'waiting'}}),
    task('direct', 'Shared', 10, {main_concurrency_warning: {peer_count: 2}}),
    task('cleaned', 'Cleaned up', 5, {worktree: {branch_name: branch, status: 'cleaned'}}),
  ]);
  h.search('needle');
  h.advance(220);
  h.requests[0].reply([hit('managed', 'needle'), hit('waiting', 'needle'), hit('direct', 'needle'), hit('cleaned', 'needle')]);
  await settle();

  const [managed, waiting, direct, cleaned] = h.list.querySelectorAll('a.task');
  for (const row of [managed, waiting, direct]) {
    assert.deepEqual(row.children.map(node => node.className), ['task-top', 'task-bottom', 'task-worktree-row', 'task-search-snippet']);
    assert.equal(row.querySelector('.task-bottom').querySelector('.worktree-badge'), undefined);
    assert.equal(row.querySelector('.task-worktree-row').querySelector('.row-actions'), row.querySelector('.row-actions'));
  }
  assert.equal(managed.querySelector('.worktree-badge-text').textContent, 'wt ' + branch);
  assert.equal(managed.querySelector('.worktree-badge').title, branch + ' · 看板托管');
  assert.equal(waiting.querySelector('.worktree-badge-warning').textContent, '等待主目录空闲');
  assert.equal(waiting.querySelector('.state-tag').hidden, true);
  assert.equal(direct.querySelector('.worktree-badge-warning').textContent, '主目录并发');
  assert.equal(cleaned.querySelector('.task-worktree-row'), undefined);
});

test('keeps instant metadata hits ahead of message-only hits, including pinned and grouped results', async () => {
  const h = harness([
    task('body-newer', 'Release', 30, {project_name: 'AAA'}),
    task('body-pinned', 'Planning', 20, {pinned: true}),
    task('title-newer', 'needle notes', 11, {project_name: 'ZZZ'}),
    task('title-older', 'needle summary', 10, {project_name: 'BBB'}),
  ]);
  h.search('needle');
  assert.deepEqual(h.rows(), ['title-newer', 'title-older']);
  h.advance(220);
  h.requests[0].reply([
    hit('body-newer', 'needle'), hit('body-pinned', 'needle'), hit('title-older', 'another needle'),
  ]);
  await settle();
  assert.deepEqual(h.rows(), ['title-newer', 'title-older', 'body-pinned', 'body-newer']);
  assert.equal(h.list.querySelectorAll('.task-search-snippet').length, 3);
  h.scope.setListMode('project');
  assert.deepEqual(h.rows(), ['title-older', 'title-newer', 'body-pinned', 'body-newer']);
  assert.equal(h.requests.length, 1);
});

test('drops superseded responses and clears both rendered and pending hits', async () => {
  const h = harness([task('old', 'Notes', 10), task('new', 'Planning', 20)]);
  h.search('older');
  h.advance(220);
  h.search('newer');
  assert.equal(h.requests[0].signal.aborted, true);
  h.advance(220);
  h.requests[1].reply([hit('new', 'newer message')]);
  await settle();
  h.requests[0].reply([hit('old', 'older message')]);
  await settle();
  assert.deepEqual(h.rows(), ['new']);
  assert.equal(h.list.querySelector('.task-search-mark').textContent, 'newer');
  h.clear();
  assert.deepEqual(h.rows(), ['new', 'old']);
  assert.equal(h.list.querySelector('.task-search-snippet'), undefined);

  h.search('unfinished');
  h.advance(220);
  h.clear();
  assert.equal(h.requests[2].signal.aborted, true);
  h.requests[2].reply([hit('old', 'unfinished message')]);
  await settle();
  assert.equal(h.list.querySelector('.task-search-snippet'), undefined);
});

test('invalidates search on computer and archived-view changes and degrades to metadata on failure', async () => {
  const h = harness([task('shared-id', 'Local notes', 10)]);
  h.search('needle');
  h.advance(220);
  h.switchComputer('remote', [
    task('shared-id', 'Remote notes', 10),
    task('archived', 'needle archive', 20, {board_archived: true}),
  ]);
  assert.equal(h.requests[0].signal.aborted, true);
  h.requests[0].reply([hit('shared-id', 'local needle')]);
  await settle();
  assert.deepEqual(h.rows(), []);
  h.advance(220);
  assert.equal(h.requests[1].computer, 'remote');
  h.requests[1].reply([hit('shared-id', 'remote needle')]);
  await settle();
  assert.equal(h.list.querySelector('.task-search-snippet').textContent, '消息 remote needle');

  h.scope.setStatusFilter('archived');
  assert.deepEqual(h.rows(), ['archived']);
  assert.equal(h.list.querySelector('.task-search-snippet'), undefined);
  h.advance(220);
  assert.match(h.requests[2].path, /include_archived=1$/);
  h.requests[2].reply([], 403);
  await settle();
  assert.deepEqual(h.rows(), ['archived']);
});

test('share guests only search visible metadata', () => {
  const h = harness([task('shared', 'Shared notes', 10)], {guest: true});
  h.search('shared');
  assert.deepEqual(h.rows(), ['shared']);
  h.search('message-only');
  h.advance(1000);
  assert.equal(h.requests.length, 0);
  assert.match(h.list.querySelector('.sidebar-empty').textContent, /没有找到匹配/);
});
