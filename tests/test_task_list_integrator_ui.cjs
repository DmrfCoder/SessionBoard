'use strict';

const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {test} = require('node:test');
const vm = require('node:vm');
const path = require('node:path');

class Element {
  constructor(tagName) {
    this.tagName = tagName;
    this.children = [];
    this.dataset = {};
    this.className = '';
    this.classList = {add: name => { this.className += ' ' + name; }};
    this.listeners = {};
    this.text = '';
  }
  get textContent() { return this.text + this.children.map(child => child.textContent).join(''); }
  set textContent(value) { this.text = String(value); this.children = []; }
  set innerHTML(value) {
    // Existing sidebar icons use constant SVG. All data-bearing elements must use text.
    assert.match(this.className, /^(project-folder|status-icon |row-pin|pin-indicator)/);
    assert.match(value, /^<svg /);
  }
  setAttribute(name) { assert.notEqual(name, 'style'); }
  addEventListener(name, run) { this.listeners[name] = run; }
  append(...children) { this.children.push(...children); }
  prepend(...children) { this.children.unshift(...children); }
  click() { return this.listeners.click({preventDefault() {}, stopPropagation() {}}); }
  querySelector(selector) {
    for (const child of this.children) {
      if (child.className.split(' ').includes(selector.slice(1))) return child;
      const match = child.querySelector(selector);
      if (match) return match;
    }
    return null;
  }
}

function setup(rows) {
  const requests = [];
  const context = vm.createContext({
    document: {createElement: tag => new Element(tag), querySelectorAll: () => []},
    localStorage: {getItem: key => key === 'board-list-mode' ? 'project' : null, setItem() {}},
    tasks: rows, selected: null,
    boardPath: value => value,
    hostIcon: () => new Element('span'),
    uiText: (_key, fallback) => fallback,
    dateTime: new Intl.DateTimeFormat('zh-CN'),
    fetch: async (url, options) => {
      requests.push({url, body: JSON.parse(options.body)});
      return {ok: true};
    },
  });
  const files = ['task-row.js', 'worktree.js', 'task-list.js'].map(name =>
    readFileSync(path.join(__dirname, '../web/src/legacy', name), 'utf8'));
  vm.runInContext(files.join('\n') + '\nrenderList=()=>{};', context);
  return {context, requests};
}

function row(sessionId, fields = {}) {
  return {session_id: sessionId, title: sessionId, project_name: '示例仓库', project_root: '/team/repo',
    status: 'completed', created_at: 1733540000, updated_at: 1733540000, ...fields};
}

test('repository integrator is first in its project even when globally pinned and stays after batch archive', async () => {
  const first = row('integrator', {is_repo_integrator: true, pinned: true, created_at: 100});
  const second = row('newest', {created_at: 1733540020});
  const other = row('other', {project_root: '/another/repo', is_repo_integrator: true});
  const {context, requests} = setup([second, first, other]);
  const groups = context.listRows();
  assert.equal(groups.length, 2);
  assert.deepEqual(groups.map(group => group.querySelector('.project-name').textContent).join(','), '示例仓库,示例仓库');
  assert.equal(groups[0].querySelector('.project-archive').hidden, true);
  const project = groups[1];
  const ids = group => group.querySelector('.project-children').children.map(child => child.dataset.sessionId);
  assert.deepEqual(ids(project), ['integrator', 'newest']);
  project.querySelector('.project-head').click();
  assert.deepEqual(ids(context.listRows()[1]), ['integrator']);
  await project.querySelector('.project-archive').click();
  assert.deepEqual(requests, [{url: '/api/sessions/newest/archive', body: {archived: true}}]);
  assert.equal(first.board_archived, undefined);
  assert.deepEqual(ids(context.listRows()[1]), ['integrator']);
});

test('repository integrator row shows its badge and refreshes the subtitle with each deployment state', () => {
  const info = {status: 'idle', last_deployed_commit: '123456789abcdef'};
  const task = row('integrator', {is_repo_integrator: true, integrator: info});
  const {context} = setup([task]);
  const subtitle = () => {
    const group = context.listRows()[0];
    const top = group.querySelector('.task-top');
    const title = top.querySelector('.task-title');
    assert.deepEqual(title.children.map(child => child.textContent), ['集成与发布', '示例仓库']);
    assert.equal(title.children[0], title.querySelector('.task-integrator-badge'));
    assert.deepEqual(top.children, [title, top.querySelector('.task-time')]);
    const bottom = group.querySelector('.task-bottom');
    assert.deepEqual(bottom.children, [bottom.querySelector('.task-integrator-subtitle')]);
    return bottom.textContent;
  };
  assert.equal(subtitle(), '空闲 · 已部署 12345678');
  const signature = context.worktreeRowSignature(task);
  Object.assign(info, {pending_merge_count: 3, pending_deploy_count: 2});
  assert.equal(subtitle(), '待合回 3 · 待部署 2');
  assert.notEqual(context.worktreeRowSignature(task), signature);
  info.status = 'deploying';
  info.active_batch = {batch_seq: 8, batch_size: 2, state: 'started'};
  assert.equal(subtitle(), '第 8 批发布中（含 2 笔改动）');
  info.status = 'blocked';
  info.latest_batch = {...info.active_batch, state: 'blocked'};
  delete info.active_batch;
  assert.equal(subtitle(), '第 8 批部署受阻');
});
