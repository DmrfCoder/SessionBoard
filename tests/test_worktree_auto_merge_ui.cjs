'use strict';

const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

class Element {
  constructor(tag) {
    this.tagName = tag;
    this.id = '';
    this.className = '';
    this.classList = {
      add: name => { this.className += ' ' + name; },
      remove: name => { this.className = this.className.split(' ').filter(item => item !== name).join(' '); },
      toggle: (name, enabled) => {
        this.classList.remove(name);
        if (enabled) this.classList.add(name);
      },
    };
    this.children = [];
    this.dataset = {};
    this.attributes = {};
    this.listeners = {};
    this.checked = false;
    this.disabled = false;
    this.text = '';
  }

  get childNodes() { return this.children; }
  get firstChild() { return this.children[0] || null; }
  get nextSibling() {
    const siblings = this.parentNode?.children;
    return siblings?.[siblings.indexOf(this) + 1] || null;
  }
  get options() { return this.children; }
  get textContent() { return this.text + this.children.map(node => node.textContent).join(''); }
  set textContent(text) { this.text = String(text); this.children = []; }
  set innerHTML(value) { assert.fail('unexpected HTML assignment: ' + value); }
  setAttribute(name, value) {
    assert.notEqual(name, 'style', 'unexpected inline styles');
    this.attributes[name] = String(value);
  }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  append(...nodes) { for (const node of nodes) this.insertBefore(node, null); }
  prepend(...nodes) { const first = this.firstChild; for (const node of nodes) this.insertBefore(node, first); }
  insertBefore(node, reference) {
    node.remove();
    node.parentNode = this;
    this.children.splice(reference ? this.children.indexOf(reference) : this.children.length, 0, node);
  }
  remove() {
    if (!this.parentNode) return;
    const siblings = this.parentNode.children;
    const index = siblings.indexOf(this);
    if (index !== -1) siblings.splice(index, 1);
    this.parentNode = null;
  }
  add(option) { this.append(option); }
  replaceChildren(...nodes) {
    for (const child of [...this.children]) child.remove();
    this.text = '';
    this.append(...nodes);
  }
  contains(element) { return this === element || this.children.some(node => node.contains(element)); }
  fire(event) { return this.listeners[event](); }
  querySelector(selector) { return this.findAll(matchesClass(selector.slice(1)))[0] || null; }

  findAll(predicate) {
    return this.children.flatMap(node => [
      ...(predicate(node) ? [node] : []),
      ...node.findAll(predicate),
    ]);
  }
}

const document = {createElement: tag => new Element(tag), activeElement: null};
const matchesClass = name => node => node.className.split(' ').includes(name);
const wtControl = name => node => node.dataset.wtControl === name;
const withText = (tag, text) => node => node.tagName === tag && node.textContent === text;
const legacy = name => readFileSync(path.join(__dirname, '../web/src/legacy', name), 'utf8');
const reply = (data, status = 200) => ({ok: status < 400, status, text: async () => JSON.stringify(data)});

function setup(handleRequest, task) {
  const detail = new Element('div');
  const requests = [];
  const context = vm.createContext({
    document,
    Option: function (text, value) {
      const option = new Element('option');
      option.textContent = text;
      option.value = value;
      return option;
    },
    $: id => id === 'worktree-detail' ? detail : null,
    fetch: async (url, options) => {
      const request = {url, method: options.method || 'GET', body: options.body && JSON.parse(options.body)};
      requests.push(request);
      return handleRequest(request);
    },
    setTimeout,
    clearTimeout,
    tasks: task ? [task] : [],
    selected: task?.session_id,
    refresh: async () => {},
    renderList: () => {},
  });
  vm.runInContext(['api.js', 'worktree.js', 'draft.js'].map(legacy).join('\n'), context);
  return {context, detail, requests};
}

const preflight = {
  ok: true,
  is_git_repo: true,
  default_enable_worktree: true,
  current_branch: 'main',
  branches: ['main', 'develop'],
};

test('new Worktree defaults to on and a manual opt-out survives refresh and reaches POST /api/threads', async () => {
  let preflightReply = preflight;
  const {context, requests} = setup(({url}) => reply(url.endsWith('/preflight') ? preflightReply : {ok: true}));
  const create = new Element('div');
  create.id = 'new-task-worktree';
  const choice = context.updateWorktreeChoice(create, null, {cwd: '/repo', host: 'codex'});
  await choice.pending;
  const checkbox = () => create.findAll(wtControl('auto-merge'))[0];
  assert.equal(checkbox().checked, true);

  const draft = new Element('div');
  draft.id = 'draft-worktree';
  context.updateWorktreeChoice(draft, choice, {cwd: '/repo', host: 'codex'});
  const launch = await context.worktreeLaunchChoice(choice);
  await context.createDraftThread({worktree: choice}, {host: 'codex'}, launch, () => true);
  assert.equal(requests.at(-1).url, '/api/threads');
  assert.equal(requests.at(-1).method, 'POST');
  assert.equal(requests.at(-1).body.worktree_auto_merge, true);
  assert.equal(launch.worktree_mode, 'worktree');

  const draftCheckbox = () => draft.findAll(wtControl('auto-merge'))[0];
  draftCheckbox().checked = false;
  draftCheckbox().fire('change');
  preflightReply = {...preflight, needs_disk_confirm: true, repo_preference: 'wait_main'};
  const base = draft.findAll(wtControl('base'))[0];
  base.value = 'develop';
  base.fire('change');
  const waiting = await context.worktreeLaunchChoice(choice);
  await context.createDraftThread({worktree: choice}, {host: 'codex'}, waiting, () => true);
  assert.equal(draftCheckbox().checked, false);
  assert.equal(requests.at(-1).body.worktree_mode, 'wait_main');
  assert.equal(requests.at(-1).body.worktree_auto_merge, false);
});

test('new choice uses the server default and retains an explicit override during forced preflight', async () => {
  const {context} = setup(() => reply({...preflight, default_auto_merge_on_complete: false}));
  const create = new Element('div');
  const choice = context.updateWorktreeChoice(create, null, {cwd: '/repo', host: 'codex'});
  await choice.pending;
  const checkbox = create.findAll(wtControl('auto-merge'))[0];
  assert.equal(checkbox.checked, false);
  checkbox.checked = true;
  checkbox.fire('change');
  context.showWorktreeDiskChoice = async () => ({mode: 'worktree', confirmed: true});
  const launch = await context.worktreeLaunchChoice(choice, {...preflight, default_auto_merge_on_complete: false});
  assert.equal(launch.worktree_auto_merge, true);
});

test('wait promotion carries the stored opt-out', async () => {
  const task = {session_id: 'queued', worktree_wait: {status: 'waiting', host: 'codex', worktree_auto_merge: false}};
  const {context, requests} = setup(() => reply({ok: true, session_id: task.session_id}), task);
  context.renderWorktreeDetail(task);
  const state = vm.runInContext('worktreeDetailState', context);
  await context.promoteWorktreeWait(state);
  assert.deepEqual(requests[0], {
    url: '/api/sessions/queued/worktree/wait-promote',
    method: 'POST',
    body: {claude_trust_worktree: false, worktree_auto_merge: false},
  });
  delete task.worktree_wait.worktree_auto_merge;
  await context.promoteWorktreeWait(state);
  assert.equal(Object.hasOwn(requests[1].body, 'worktree_auto_merge'), false);
});

test('a running session saves its own switch, disables it in flight, and rolls back failed changes', async () => {
  const task = {
    session_id: 'running/session',
    status: 'running',
    worktree: {managed_by_tower: true, status: 'active'},
  };
  let respond;
  const {context, detail, requests} = setup(({method}) =>
    method === 'GET' ? reply({ok: true}) : new Promise(resolve => { respond = resolve; }), task);
  context.renderWorktreeDetail(task);
  const checkbox = () => detail.findAll(matchesClass('worktree-auto-merge-toggle'))[0].children[0];
  assert.equal(checkbox().checked, true);
  assert.equal(checkbox().disabled, false);
  checkbox().checked = false;
  const pending = checkbox().fire('change');
  assert.equal(checkbox().disabled, true);
  assert.deepEqual(requests.at(-1), {
    url: '/api/sessions/running%2Fsession/worktree/settings',
    method: 'POST',
    body: {auto_merge_on_complete: false},
  });
  const saved = {...task.worktree, auto_merge_on_complete: false};
  task.worktree.auto_merge = {state: 'merged', target_branch: 'main'};
  context.renderWorktreeDetail(task);
  respond(reply({ok: true, worktree: saved}));
  await pending;
  assert.equal(task.worktree.auto_merge_on_complete, false);
  assert.equal(checkbox().checked, false);
  assert.equal(checkbox().disabled, false);
  assert.match(detail.textContent, /已关闭本会话的自动合回/);
  assert.match(detail.textContent, /已合回 main/);

  checkbox().checked = true;
  const failed = checkbox().fire('change');
  respond(reply({ok: false, error: '无权修改'}, 403));
  await failed;
  assert.equal(task.worktree.auto_merge_on_complete, false);
  assert.equal(checkbox().checked, false);
  assert.equal(checkbox().disabled, false);
  assert.match(detail.textContent, /保存自动合回设置失败。无权修改/);
});

test('managed Worktree shows merging, merged, and blocked results, with literal conflict filenames', () => {
  const task = {
    session_id: 'result',
    worktree: {managed_by_tower: true, status: 'active', branch_name: 'tower/result'},
  };
  const {context, detail} = setup(() => reply({ok: true}), task);
  const render = (state, fields) => {
    task.worktree.auto_merge = {state, target_branch: 'main', ...fields};
    context.renderWorktreeDetail(task);
  };
  render('merging');
  assert.match(detail.textContent, /正在自动合回 main…/);
  assert.equal(detail.findAll(withText('button', '合并回主仓'))[0].disabled, true);
  render('merged');
  assert.match(detail.textContent, /已合回 main/);
  assert.equal(detail.findAll(withText('button', '合并回主仓')).length, 0);
  for (const label of ['查看 Diff', '基于主分支部署', '清理隔离目录']) {
    assert.equal(detail.findAll(withText('button', label))[0].disabled, false);
  }
  const filename = '<img src=x onerror=alert(1)>.js';
  render('blocked', {blockers: ['merge_conflict'], conflict_files: [filename]});
  const warning = detail.findAll(matchesClass('worktree-auto-merge-blocked'))[0];
  assert.match(warning.textContent, /合并预检发现冲突/);
  assert.equal(warning.findAll(withText('li', '冲突文件 ' + filename)).length, 1);
  assert.equal(warning.findAll(node => node.tagName === 'img').length, 0);
  assert.equal(warning.findAll(withText('button', '合并回主仓'))[0].disabled, false);
  const message = '<img src=x onerror=alert(1)> 主仓受阻';
  render('blocked', {message});
  const explanation = detail.findAll(node => node.attributes.role === 'alert')[0];
  assert.equal(explanation.textContent, '自动合回 main 受阻。' + message);
  assert.equal(explanation.children.length, 0);
  render('skipped');
  assert.equal(detail.findAll(matchesClass('worktree-auto-merge-result')).length, 0);
  assert.equal(detail.findAll(matchesClass('worktree-auto-merge-blocked')).length, 0);

  for (const status of ['creating', 'cleaned', 'orphaned']) {
    task.worktree.status = status;
    context.renderWorktreeDetail(task);
    assert.equal(detail.findAll(matchesClass('worktree-auto-merge-toggle')).length, 0);
  }
  task.worktree = {managed_by_tower: false, status: 'active'};
  context.renderWorktreeDetail(task);
  assert.equal(detail.findAll(matchesClass('worktree-auto-merge-toggle')).length, 0);
});

test('auto-merge queue and automatic conflict resolution show progress without disabling the switch', () => {
  const task = {
    session_id: 'retrying',
    worktree: {managed_by_tower: true, status: 'active'},
  };
  const {context, detail} = setup(() => reply({ok: true}), task);
  const render = (state, fields) => {
    task.worktree.auto_merge = {state, target_branch: 'release/current', ...fields};
    context.renderWorktreeDetail(task);
    for (const label of ['合并回主仓', '清理隔离目录']) {
      assert.equal(detail.findAll(withText('button', label))[0].disabled, true);
    }
    assert.equal(detail.findAll(withText('button', '查看 Diff'))[0].disabled, false);
    assert.equal(detail.findAll(matchesClass('worktree-auto-merge-toggle'))[0].children[0].disabled, false);
    return detail.findAll(node => node.attributes.role === 'status')[0];
  };
  const queue = render('queued', {retry_count: 2, max_retries: 8});
  assert.equal(queue.textContent, '主干忙碌，已排队等待自动合回 release/current（已重试 2/8 次）');
  const dirty = render('queued', {blocker: 'main_repo_dirty'});
  assert.equal(dirty.textContent, '主干目录有未提交改动，待主干干净后将自动合回 release/current');

  const filename = '<img src=x onerror=alert(1)>.js';
  const resolving = render('resolving_conflict', {
    attempt: 1, max_attempts: 3, conflict_files: [filename, 'a.js', 'b.js', 'c.js'],
  });
  assert.equal(resolving.text, '检测到与 release/current 冲突，已自动派发解冲突并复测（第 1/3 次）');
  assert.deepEqual(resolving.findAll(node => node.tagName === 'li').map(node => node.textContent), [
    '冲突文件 ' + filename, '冲突文件 a.js', '冲突文件 b.js', '另有 1 个冲突文件',
  ]);
  assert.equal(resolving.findAll(node => node.tagName === 'img').length, 0);
  const withoutCount = render('resolving_conflict', {});
  assert.equal(withoutCount.textContent, '检测到与 release/current 冲突，已自动派发解冲突并复测');
});

test('busy auto-merge banners name the first peer and only link to a visible session', () => {
  const parent = {session_id: 'deploy-parent', title: '<img src=x onerror=alert(1)>'};
  const task = {
    session_id: 'waiting-worktree',
    worktree: {managed_by_tower: true, status: 'active'},
  };
  const {context, detail} = setup(() => reply({ok: true}), task);
  const selections = [];
  context.select = (...args) => selections.push(args);
  const buttons = () => detail.findAll(withText('button', '查看占用会话'));
  for (const state of ['queued', 'blocked']) {
    const role = state === 'queued' ? 'status' : 'alert';
    task.worktree.auto_merge = {
      state, blocker: 'main_checkout_busy', target_branch: 'main',
      message: '主干忙碌（占用会话「' + parent.title + '」）',
      busy_sessions: [{...parent, status: 'running'}],
    };
    context.renderWorktreeDetail(task);
    const explanation = detail.findAll(node => node.attributes.role === role)[0];
    assert.equal(explanation.textContent.split(parent.title).length, 2);
    assert.equal(explanation.findAll(node => node.tagName === 'img').length, 0);
    assert.equal(buttons().length, 0);

    context.tasks.push(parent);
    context.renderWorktreeDetail(task);
    assert.equal(buttons().length, 1);
    const button = buttons()[0];
    button.fire('click');
    context.tasks.pop();
    button.fire('click');
    context.renderWorktreeDetail(task);
    assert.equal(buttons().length, 0);
  }
  assert.deepEqual(selections, [[parent.session_id, true], [parent.session_id, true]]);
});

test('deferred deployment is explained before merge and replaced by the handoff result', () => {
  const command = 'make deploy TOKEN=<sensitive>';
  const task = {
    session_id: 'deferred',
    worktree: {managed_by_tower: true, status: 'active', deferred_deploy: {requested: true, blocked_command: command}},
  };
  const {context, detail} = setup(() => reply({ok: true}), task);
  const render = () => context.renderWorktreeDetail(task);
  render();
  assert.match(detail.textContent, /已拦截隔离区直发，完成后将合回主干再触发部署/);
  assert.ok(!detail.textContent.includes(command));
  const autoMerge = task.worktree.auto_merge = {state: 'merged', target_branch: 'main'};
  render();
  assert.match(detail.textContent, /已合回 main/);
  assert.doesNotMatch(detail.textContent, /已拦截隔离区直发/);

  autoMerge.deploy_handoff = {state: 'queued', target_branch: 'release/current'};
  render();
  assert.match(detail.textContent, /已合回 release\/current，等待主干空闲后在主干目录自动部署/);
  const blockedMessage = '<img src=x onerror=alert(1)> 检出已变更';
  autoMerge.deploy_handoff = {state: 'blocked', message: blockedMessage};
  render();
  const warning = detail.findAll(node => node.attributes.role === 'alert')[0];
  assert.equal(warning.textContent, '已合回 main，主干部署受阻。' + blockedMessage);
  assert.equal(warning.children.length, 0);
  assert.equal(detail.findAll(withText('button', '重试主干部署'))[0].disabled, false);
});

test('a started handoff opens its deployment session when it appears in the current list', () => {
  const task = {
    session_id: 'origin',
    worktree: {managed_by_tower: true, status: 'active', auto_merge: {
      state: 'merged', target_branch: 'main', deploy_handoff: {state: 'started'},
    }},
  };
  const {context, detail} = setup(() => reply({ok: true}), task);
  const button = () => detail.findAll(withText('button', '查看主干部署会话'))[0];
  const navigateCalls = [];
  context.navigateToTask = id => navigateCalls.push(id);
  context.renderWorktreeDetail(task);
  assert.match(detail.textContent, /已合回 main，并在主干目录发起部署/);
  assert.equal(button(), undefined);

  const deploySessionId = 'deploy/session';
  task.worktree.auto_merge.deploy_handoff.deploy_session_id = deploySessionId;
  context.renderWorktreeDetail(task);
  assert.equal(button(), undefined);
  context.tasks.push({session_id: deploySessionId});
  context.renderWorktreeDetail(task);
  const foundButton = button();
  foundButton.fire('click');
  assert.deepEqual(navigateCalls, [deploySessionId]);

  context.tasks.pop();
  foundButton.fire('click');
  assert.deepEqual(navigateCalls, [deploySessionId]);
  context.renderWorktreeDetail(task);
  assert.equal(button(), undefined);
});

test('a manual merge response renders its top-level deployment handoff with auto-merge disabled', async () => {
  const task = {
    session_id: 'manual-merge',
    worktree: {managed_by_tower: true, status: 'active', auto_merge_on_complete: false},
  };
  const {context, detail} = setup(() => reply({ok: true}), task);
  const deploySessionId = 'manual-deploy';
  context.tasks.push({session_id: deploySessionId});
  const navigateCalls = [];
  context.navigateToTask = id => navigateCalls.push(id);
  context.renderWorktreeDetail(task);
  const state = vm.runInContext('worktreeDetailState', context);
  await context.refreshAfterWorktreeAction(state, {record: {
    ...task.worktree, status: 'merged', auto_merge: null,
    deploy_handoff: {state: 'started', target_branch: 'release/current', deploy_session_id: deploySessionId},
  }}, '已合入主仓。');

  assert.match(detail.textContent, /已合回 release\/current，并在主干目录发起部署/);
  const button = detail.findAll(withText('button', '查看主干部署会话'))[0];
  assert.ok(button);
  button.fire('click');
  assert.deepEqual(navigateCalls, [deploySessionId]);
});

test('a blocked deployment handoff retains the link to the deployment session', () => {
  const deploySessionId = 'blocked-deploy';
  const task = {
    session_id: 'blocked-deploy-origin',
    worktree: {managed_by_tower: true, status: 'active', auto_merge: {
      state: 'merged', target_branch: 'main',
      deploy_handoff: {state: 'blocked', deploy_session_id: deploySessionId, message: '部署会话异常结束'},
    }},
  };
  const {context, detail} = setup(() => reply({ok: true}), task);
  context.tasks.push({session_id: deploySessionId});
  const navigateCalls = [];
  context.navigateToTask = id => navigateCalls.push(id);
  context.renderWorktreeDetail(task);

  assert.match(detail.textContent, /主干部署受阻。部署会话异常结束/);
  const button = detail.findAll(withText('button', '查看主干部署会话'))[0];
  assert.ok(button);
  button.fire('click');
  assert.deepEqual(navigateCalls, [deploySessionId]);
});

test('a no-changes merge at the recorded HEAD offers redeployment until Git reports new work', async () => {
  const task = {session_id: 'no-changes', worktree: {
    managed_by_tower: true, status: 'active',
    meta: {merged_head: 'worktree-head', merged_target: 'release/current', deploy_session_ids: [{session_id: 'prior-deploy'}]},
    auto_merge: {state: 'skipped', reason: 'no_changes', merged_commit: 'main-head'},
  }};
  const status = {head_commit: 'worktree-head', has_uncommitted: false, has_unmerged_unpushed: false};
  const {context, detail} = setup(() => reply({ok: true, status_detail: status}), task);
  const button = label => detail.findAll(withText('button', label))[0];
  const render = async () => {
    context.renderWorktreeDetail(task);
    await new Promise(resolve => setImmediate(resolve));
  };
  await render();
  const badge = detail.findAll(matchesClass('worktree-auto-merge-success'))[0];
  assert.equal(badge.textContent, '已合回 release/current');
  assert.equal(button('合并回主仓'), undefined);
  assert.ok(matchesClass('subtle-button')(button('基于主分支重新部署')));

  for (const change of [
    {has_uncommitted: true}, {has_unmerged_unpushed: true}, {head_commit: 'new-head'},
  ]) {
    Object.assign(status, {head_commit: 'worktree-head', has_uncommitted: false, has_unmerged_unpushed: false}, change);
    task.worktree.auto_merge.at = (task.worktree.auto_merge.at || 0) + 1;
    await render();
    assert.equal(detail.findAll(matchesClass('worktree-auto-merge-success')).length, 0);
    assert.equal(button('合并回主仓').disabled, false);
    assert.equal(button('合回并部署').disabled, false);
  }
});

test('hidden deployment shows the live phase, locks Git actions, and can retry when blocked', async () => {
  const handoff = {state: 'queued', target_branch: 'main'};
  const task = {session_id: 'hidden-origin', status: 'completed', worktree: {
    managed_by_tower: true, status: 'active', auto_merge: {state: 'merged'}, deploy_handoff: handoff,
  }};
  const {context, detail, requests} = setup(({method}) => reply(method === 'POST'
    ? {ok: true, deploy_handoff: {state: 'queued', target_branch: 'main'}} : {ok: true}), task);
  const render = () => context.renderWorktreeDetail(task);
  const button = label => detail.findAll(withText('button', label))[0];
  render();
  assert.match(detail.textContent, /已合回 main，等待主干空闲后在主干目录自动部署/);
  assert.equal(button('基于主分支部署').disabled, true);
  assert.match(button('清理隔离目录').title, /已排队/);

  Object.assign(handoff, {state: 'started', deploy_session_id: 'hidden-child'});
  task.worktree_deploy_running = true;
  render();
  assert.match(detail.textContent, /已合回 main，正在主干目录执行部署…/);
  assert.equal(button('查看主干部署会话'), undefined);
  assert.equal(button('基于主分支重新部署').disabled, true);
  assert.equal(button('清理隔离目录').disabled, true);

  task.worktree.auto_merge.state = 'skipped';
  render();
  assert.equal(button('合并回主仓').disabled, true);
  assert.equal(button('合回并部署').disabled, true);

  task.worktree.auto_merge.state = 'merged';
  task.worktree_deploy_running = false;
  task.worktree.deploy_completed = true;
  render();
  assert.match(detail.textContent, /已合回 main，主干部署已完成/);
  assert.equal(button('基于主分支重新部署').disabled, false);
  assert.equal(button('清理隔离目录').disabled, false);

  task.worktree.deploy_completed = false;
  Object.assign(handoff, {state: 'blocked', message: '主仓受阻，请查看部署会话'});
  render();
  assert.match(detail.textContent, /主干部署受阻。主仓受阻，请查看当前对话中的部署过程/);
  await button('重试主干部署').fire('click');
  assert.deepEqual(requests.find(request => request.method === 'POST'), {
    url: '/api/sessions/hidden-origin/worktree/merge', method: 'POST',
    body: {commit_dirty: true, cleanup_after: false, deploy_after_merge: true},
  });
  assert.match(detail.textContent, /等待主干空闲后在主干目录自动部署/);
});

test('deployment milestones and conclusions stay visible while child steps fold by deployment', () => {
  const task = {session_id: 'parent', status: 'completed', team: {enabled: true, status: 'idle'}};
  const {context} = setup(() => reply({ok: true}), task);
  const messages = new Element('div');
  const cardSessions = [];
  Object.assign(context, {
    messages, messageNodes: new Map(), finalOnly: true, selectedProvider: () => 'codex',
    conversationScroller: {beforeRender() {}, afterRender() {}}, optimisticItems: () => [],
    assistantLabel: (label, host) => { label.textContent = host; },
    renderMarkdown: (node, text) => { node.textContent = text; },
    renderTeamEventCard: (item, sid) => {
      cardSessions.push(sid);
      return Object.assign(new Element('div'), {textContent: item.text});
    },
  });
  vm.runInContext(['i18n.js', 'messages.js', 'conversation.js'].map(legacy).join('\n'), context);
  const mergeEvent = {role: 'event', kind: 'worktree_deploy_event', phase: 'event', event_state: 'running',
    target_branch: 'release/current', merged_commit: '1234567890abcdef', title: '已合回',
    text: '<img src=x onerror=alert(1)>'};
  const child = (group, text, fields) => ({
    role: 'assistant', worktree_deploy_child: true, worktree_deploy_branch: 'release/current',
    worktree_deploy_group: 'deploy:' + group, worktree_deploy_session_id: group, text, ...fields,
  });
  const final = child('first', '部署通过', {phase: 'final_answer', team_meta: {kind: 'role_live'}});
  assert.equal(context.isTeamOrchestrationItem(final), false);
  const complete = {...mergeEvent, event_state: 'completed', post_deploy_commit: {state: 'committed', commit: 'a1b2c3d4e5f6'}};
  context.serverMessages = [
    {role: 'assistant', phase: 'final_answer', text: '原会话编排', team_meta: {kind: 'handoff'}},
    mergeEvent,
    child('first', '构建', {phase: 'commentary'}),
    child('first', '发布', {phase: 'commentary'}),
    child('first', '子会话分工', {phase: 'final_answer', team_meta: {kind: 'plan'}}),
    final,
    child('second', '再次构建', {phase: 'commentary'}),
    complete,
  ];
  context.renderConversation();
  assert.deepEqual(cardSessions, ['parent', 'first']);
  const [orchestration, milestone, process, conclusion, repeated, receipt] = messages.children;
  assert.equal(orchestration.className, 'team-orchestration-group');
  assert.match(milestone.textContent, /主干部署中… · 已合回 release\/current · 12345678/);
  assert.ok(milestone.textContent.includes(mergeEvent.text));
  assert.equal(milestone.findAll(node => node.tagName === 'img').length, 0);
  assert.equal(messages.findAll(matchesClass('worktree-deploy-process')).length, 2);
  assert.equal(process.tagName, 'details');
  assert.equal(process.open, false);
  assert.equal(process.firstChild.textContent, '主干部署过程');
  assert.match(process.textContent, /构建.*发布.*子会话分工/);
  assert.doesNotMatch(process.textContent, /部署通过|再次构建/);
  assert.match(repeated.textContent, /再次构建/);
  assert.equal(conclusion.querySelector('.worktree-deploy-reply-badge').textContent, '主干部署 · release/current');
  assert.match(conclusion.textContent, /部署通过/);
  assert.match(receipt.textContent, /部署完成.*a1b2c3d4/);
  const cleanReceipt = context.messageNode({...complete, post_deploy_commit: {state: 'skipped', message: '主仓干净'}});
  assert.match(cleanReceipt.textContent, /部署完成.*主仓干净/);
  process.open = true;
  context.renderConversation();
  assert.equal(messages.children[2], process);
  assert.equal(process.open, true);
});

test('an active deployment extends conversation timing and allows stopping through the original session', async () => {
  const now = Date.now();
  const task = {session_id: 'timed-parent', status: 'completed', provider: 'codex',
    team: {enabled: true, status: 'idle'}, worktree_deploy_running: true,
    turn_started_at: (now - 6000) / 1000,
  };
  const {context, requests} = setup(() => reply({ok: true, status: 'stopped'}), task);
  const usage = new Element('span');
  let tick, cleared;
  Object.assign(context, {
    $: id => id === 'detail-usage' ? usage : null, followup: null, showTask() {},
    hookQueuedProvider: () => false, setInterval: callback => { tick = callback; return 1; },
    clearInterval: timer => { cleared = timer; },
  });
  vm.runInContext(['usage.js', 'conversation.js', 'composer.js'].map(legacy).join('\n'), context);
  assert.equal(context.conversationIsRunning(task), true);
  const oldMetrics = {started_at: (now - 86000) / 1000, tokens: 3500};
  assert.equal(context.liveTurnMetricsInfo(task, now, oldMetrics).elapsedMs, 6000);
  context.renderDetailUsage(task, now);
  assert.equal(usage.textContent, '已用时 6秒');
  assert.ok(matchesClass('is-live')(usage));
  task.turn_started_at = (now - 26000) / 1000;
  tick();
  assert.equal(usage.textContent, context.usageText(task));
  assert.notEqual(usage.textContent, '已用时 6秒');
  delete task.team;
  await context.runStopAction('stop');
  assert.deepEqual(requests[0], {url: '/api/sessions/timed-parent/interrupt', method: 'POST', body: {}});
  task.worktree_deploy_running = false;
  assert.equal(context.conversationIsRunning(task), false);
  tick();
  assert.equal(cleared, 1);
});

for (const source of ['handoff', 'direct']) {
  test(`post-deploy commit updates the detail on ${source} and renders flagged paths as text`, () => {
    const task = {session_id: `post-commit-${source}`};
    let record = task;
    if (source === 'handoff') {
      record = {state: 'started'};
      task.worktree = {
        managed_by_tower: true,
        status: 'merged',
        deploy_handoff: record,
        auto_merge: {state: 'merged', target_branch: 'main', deploy_handoff: {state: 'started'}},
      };
    }
    const {context, detail, requests} = setup(() => reply({ok: true}), task);
    const render = () => context.renderWorktreeDetail(task);
    const banner = () => detail.findAll(matchesClass('worktree-post-deploy-commit'))[0];

    render();
    assert.equal(banner(), undefined);
    const commit = record.post_deploy_commit = {state: 'committing', pushed: false, branch: 'release/current'};
    render();
    assert.equal(detail.hidden, false);
    assert.equal(banner().attributes.role, 'status');
    assert.match(banner().textContent, /正在自动全量提交主干/);

    Object.assign(commit, {state: 'committed', commit: 'd37ae815b615b1e1'});
    render();
    assert.equal(banner().attributes.role, 'status');
    assert.equal(banner().textContent, '已自动全量提交主干 release/current（d37ae815，未自动推送远端）');

    commit.message = '已提交部署版本，未自动推送远端';
    render();
    assert.equal(banner().textContent, commit.message);

    const flaggedPath = '<img src=x onerror=alert(1)>.pem';
    const warning = '<script>alert(1)</script> 检测到疑似敏感文件';
    Object.assign(commit, {
      state: 'blocked',
      message: warning,
      flagged_files: ['.env', {path: flaggedPath}],
    });
    render();
    assert.equal(banner().attributes.role, 'alert');
    assert.ok(banner().textContent.includes(warning));
    assert.match(banner().textContent, /\.gitignore.*清理.*手动提交/);
    assert.deepEqual(banner().findAll(node => node.tagName === 'li').map(node => node.textContent), ['.env', flaggedPath]);
    assert.equal(banner().findAll(node => ['img', 'script'].includes(node.tagName)).length, 0);

    Object.assign(commit, {state: 'skipped', message: '主干工作区干净'});
    render();
    assert.equal(banner(), undefined);
    assert.doesNotMatch(detail.textContent, /主干工作区干净/);
    assert.equal(detail.hidden, source === 'direct');
    if (source === 'direct') assert.deepEqual(requests, []);
  });
}

test('a cleaned Worktree displays the most recent post-deploy commit receipt', () => {
  const handoff = {state: 'committed', at: 100, message: 'Worktree 部署回执'};
  const autoMergeHandoff = {state: 'committed', at: 50, message: '自动合回部署回执'};
  const direct = {state: 'committed', at: 200, message: '直连主干部署回执'};
  const task = {
    session_id: 'cleaned-repeat-deploy',
    worktree: {
      managed_by_tower: true, status: 'cleaned',
      deploy_handoff: {state: 'settled', post_deploy_commit: handoff},
      auto_merge: {state: 'merged', deploy_handoff: {state: 'settled', post_deploy_commit: autoMergeHandoff}},
    },
    post_deploy_commit: direct,
  };
  const {context, detail} = setup(() => reply({ok: true}), task);
  const assertReceipt = expected => {
    context.renderWorktreeDetail(task);
    const banners = detail.findAll(matchesClass('worktree-post-deploy-commit'));
    assert.deepEqual(banners.map(banner => banner.textContent), [expected.message]);
  };

  assertReceipt(direct);
  handoff.at = 300;
  assertReceipt(handoff);
  autoMergeHandoff.at = 400;
  assertReceipt(autoMergeHandoff);
  direct.at = 400;
  assertReceipt(autoMergeHandoff);

  handoff.at = Infinity;
  autoMergeHandoff.at = '500';
  direct.at = 0;
  assertReceipt(direct);
  delete direct.at;
  assertReceipt(handoff);
});

test('a newer deferred deployment takes precedence over an old handoff until a handoff is queued', () => {
  const handoff = {state: 'started', at: 100, deploy_session_id: 'previous-deploy'};
  const task = {
    session_id: 'repeat-deploy',
    worktree: {managed_by_tower: true, status: 'merged', auto_merge: {
      state: 'merged', target_branch: 'main', deploy_handoff: handoff,
    }, deferred_deploy: {requested: true, source: 'guard_blocked', at: 100}},
  };
  const {context, detail} = setup(() => reply({ok: true}), task);
  context.tasks.push({session_id: handoff.deploy_session_id});
  const intercepted = /已拦截隔离区直发，完成后将合回主干再触发部署/;
  const button = () => detail.findAll(withText('button', '查看主干部署会话'))[0];
  const render = () => context.renderWorktreeDetail(task);
  render();
  assert.doesNotMatch(detail.textContent, intercepted);
  assert.ok(button());

  task.worktree.deferred_deploy.at = 101;
  render();
  assert.match(detail.textContent, intercepted);
  assert.doesNotMatch(detail.textContent, /并在主干目录发起部署/);
  assert.equal(button(), undefined);

  handoff.state = 'queued';
  render();
  assert.doesNotMatch(detail.textContent, intercepted);
  assert.match(detail.textContent, /等待主干空闲后在主干目录自动部署/);
});

test('registered deployment sources and changes to the handoff refresh the status immediately', () => {
  const worktree = {
    managed_by_tower: true, status: 'active', meta: {default_target_branch: 'release/current'},
  };
  const task = {session_id: 'deploy-sources', worktree};
  const {context, detail, requests} = setup(() => reply({ok: true}), task);
  for (const [index, source] of ['user_prompt', 'agent_handoff', 'manual_merge_deploy'].entries()) {
    worktree.deferred_deploy = {source, requested: true, at: index + 1};
    context.renderWorktreeDetail(task);
    assert.match(detail.textContent, /已登记主分支部署，本轮合回 release\/current 后将基于主干自动部署/);
    assert.doesNotMatch(detail.textContent, /已拦截隔离区直发/);
  }
  worktree.deploy_handoff = {state: 'queued', at: 4};
  context.renderWorktreeDetail(task);
  assert.match(detail.textContent, /等待主干空闲后在主干目录自动部署/);
  worktree.deploy_handoff.state = 'started';
  context.renderWorktreeDetail(task);
  assert.match(detail.textContent, /并在主干目录发起部署/);
  worktree.deploy_handoff.at = 5;
  context.renderWorktreeDetail(task);
  assert.equal(requests.filter(request => request.url.endsWith('/status')).length, 6);
});

test('manual merge dialog sends an explicit deployment choice, including cancellation of a registered intent', async () => {
  for (const [requested, checked] of [[true, true], [false, true], [true, false], [false, false]]) {
    const task = {
      session_id: 'merge-dialog',
      worktree: {managed_by_tower: true, status: 'active', deferred_deploy: {requested}},
    };
    const handoff = {state: 'queued', at: 1, target_branch: 'main'};
    const {context, detail, requests} = setup(({url}) => {
      if (url.endsWith('/merge-preview')) return reply({ok: true, can_merge: true, target_branch: 'main'});
      if (url.endsWith('/merge')) return reply({
        ok: true, status: 'merged', record: {...task.worktree, status: 'merged'},
        ...(checked ? {deploy_handoff: handoff} : {}),
      });
      return reply({ok: true});
    }, task);
    const dialog = new Element('dialog');
    const body = new Element('div');
    dialog.querySelector = () => new Element('button');
    dialog.showModal = () => { dialog.open = true; };
    dialog.close = () => { dialog.open = false; dialog.fire('close'); };
    context.$ = id => ({
      'worktree-detail': detail, 'worktree-merge-modal': dialog, 'worktree-merge-body': body,
    })[id];
    context.renderWorktreeDetail(task);
    const done = detail.findAll(withText('button', '合并回主仓'))[0].fire('click');
    const checkbox = body.findAll(withText('label', '合回后立即基于主分支部署'))[0].children[0];
    assert.equal(checkbox.checked, requested);
    checkbox.checked = checked;
    await new Promise(resolve => setTimeout(resolve, 0));
    const apply = body.findAll(withText('button', '执行合并'))[0];
    assert.equal(apply.disabled, false);
    await apply.fire('click');
    await done;
    const merge = requests.find(request => request.url.endsWith('/worktree/merge'));
    assert.equal(merge.method, 'POST');
    assert.equal(merge.body.deploy_after_merge, checked);
    if (checked) assert.match(detail.textContent, /等待主干空闲后在主干目录自动部署/);
  }
});

test('toolbar deploys through merge with immediate progress and prevents duplicate submissions', async () => {
  const task = {session_id: 'direct-merge', worktree: {managed_by_tower: true, status: 'active'}};
  let respond;
  const {context, detail, requests} = setup(({method}) => method === 'POST' ?
    new Promise(resolve => { respond = resolve; }) : reply({ok: true}), task);
  const button = label => detail.findAll(withText('button', label))[0];
  const render = () => context.renderWorktreeDetail(task);
  for (const state of ['queued', 'merging', 'resolving_conflict']) {
    task.worktree.auto_merge = {state};
    render();
    assert.equal(button('合回并部署').disabled, true);
  }
  task.worktree.auto_merge = null;
  task.status = 'running';
  render();
  assert.equal(button('合回并部署').disabled, true);
  task.status = 'completed';
  for (const [status, autoMerge, label] of [
    ['active', null, '合回并部署'],
    ['merged', null, '基于主分支重新部署'],
    ['active', {state: 'merged'}, '基于主分支重新部署'],
  ]) {
    Object.assign(task.worktree, {status, auto_merge: autoMerge});
    render();
    const deploy = button(label);
    assert.equal(deploy.disabled, false);
    const previousPosts = requests.filter(request => request.method === 'POST').length;
    const pending = deploy.fire('click');
    assert.match(detail.textContent, /正在.*请求主分支部署…/);
    assert.equal(button(label).disabled, true);
    await deploy.fire('click');
    assert.equal(requests.filter(request => request.method === 'POST').length, previousPosts + 1);
    assert.deepEqual(requests.at(-1), {
      url: '/api/sessions/direct-merge/worktree/merge', method: 'POST',
      body: {commit_dirty: true, cleanup_after: false, deploy_after_merge: true},
    });
    respond(reply({ok: true, record: {...task.worktree, status: 'merged',
      deploy_handoff: {state: 'started', at: 4, target_branch: 'main'}}}));
    await pending;
    assert.match(detail.textContent, /并在主干目录发起部署/);
    assert.doesNotMatch(detail.textContent, /正在.*请求主分支部署…/);
  }
});

test('only automatically collected Worktrees show the quiet cleanup reason', () => {
  const task = {
    session_id: 'collected',
    worktree: {managed_by_tower: true, status: 'active', gc: {reason: 'idle_expired'}},
  };
  const {context, detail} = setup(() => reply({ok: true}), task);
  const text = /闲置副本已静默回收（改动已合入主干）/;
  context.renderWorktreeDetail(task);
  assert.doesNotMatch(detail.textContent, text);
  task.worktree.status = 'cleaned';
  for (const reason of ['idle_expired', 'quota_lru']) {
    task.worktree.gc = {reason};
    context.renderWorktreeDetail(task);
    assert.match(detail.textContent, text);
    assert.equal(detail.findAll(withText('button', '清理隔离目录')).length, 0);
    assert.equal(context.worktreeRowBadges(task).length, 0);
  }
  task.worktree.gc = null;
  context.renderWorktreeDetail(task);
  assert.doesNotMatch(detail.textContent, text);
});

test('host settings load and save the default, with explicit permission feedback on relay', async () => {
  const {createHostsTab} = await import('../web/src/settings/hosts-tab.js');
  for (const isRelay of [false, true]) {
    const root = new Element('div');
    const requests = [];
    let enabled = false;
    const net = {
      async request(url, options) {
        requests.push({url, ...options});
        if (url === '/api/worktrees/settings') {
          if (isRelay) return reply({ok: false, error: 'remote_cap'}, 403);
          enabled = JSON.parse(options.body).auto_merge_on_complete;
        }
        return reply({ok: true, settings: {auto_merge_on_complete: enabled}});
      },
    };
    const tab = createHostsTab({net, doc: document, isRelay});
    await tab.mount(root);
    assert.ok(requests.some(request => request.url === '/api/worktrees' && request.method === 'GET'));
    const card = () => root.findAll(node => node.dataset.section === 'worktree-auto-merge')[0];
    assert.match(card().textContent, /默认关闭/);
    await card().findAll(withText('button', '开启（默认）'))[0].fire('click');
    assert.equal(requests.at(-1).url, '/api/worktrees/settings');
    assert.equal(requests.at(-1).method, 'POST');
    assert.equal(requests.at(-1).headers['Content-Type'], 'application/json');
    assert.deepEqual(JSON.parse(requests.at(-1).body), {auto_merge_on_complete: true});
    if (isRelay) {
      assert.match(card().textContent, /当前设备无权修改全局 Worktree 设置/);
      assert.match(card().textContent, /默认关闭/);
    } else {
      assert.match(card().textContent, /默认开启/);
      await card().findAll(withText('button', '关闭'))[0].fire('click');
      assert.deepEqual(JSON.parse(requests.at(-1).body), {auto_merge_on_complete: false});
      assert.match(card().textContent, /默认关闭/);
    }
    tab.destroy();
  }
});

test('post-deploy commit defaults to on, saves independently, and reports a remote permission denial', async () => {
  const {createHostsTab} = await import('../web/src/settings/hosts-tab.js');
  for (const isRelay of [false, true]) {
    const root = new Element('div');
    const requests = [];
    const notifications = [];
    const settings = {auto_merge_on_complete: false};
    if (isRelay) settings.auto_commit_main_after_deploy = true;
    const net = {
      async request(url, options) {
        requests.push({url, ...options});
        if (url === '/api/worktrees/settings') {
          if (isRelay) return reply({ok: false, error: 'remote_cap'}, 403);
          Object.assign(settings, JSON.parse(options.body));
        }
        return reply({ok: true, settings});
      },
    };
    const tab = createHostsTab({net, doc: document, isRelay, onNotify: (...args) => notifications.push(args)});
    await tab.mount(root);
    const mergeCard = () => root.findAll(node => node.dataset.section === 'worktree-auto-merge')[0];
    const commitCard = () => root.findAll(node => node.dataset.section === 'worktree-auto-commit-deploy')[0];
    const button = label => commitCard().findAll(withText('button', label))[0];
    assert.equal(root.children.indexOf(commitCard()), root.children.indexOf(mergeCard()) + 1);
    assert.ok(commitCard().findAll(withText('h4', '全量部署后自动提交主干'))[0]);
    assert.match(commitCard().textContent, /默认开启.*不自动推送远端/);
    assert.equal(button('开启（默认）').attributes['aria-pressed'], 'true');
    assert.equal(requests.filter(request => request.url === '/api/worktrees' && request.method === 'GET').length, 1);

    await button('关闭').fire('click');
    assert.equal(requests.at(-1).url, '/api/worktrees/settings');
    assert.equal(requests.at(-1).method, 'POST');
    assert.deepEqual(JSON.parse(requests.at(-1).body), {auto_commit_main_after_deploy: false});
    assert.match(mergeCard().textContent, /默认关闭/);
    if (isRelay) {
      const error = commitCard().findAll(node => node.attributes.role === 'alert')[0];
      assert.match(error.textContent, /当前设备无权修改全局 Worktree 设置/);
      assert.equal(button('开启（默认）').attributes['aria-pressed'], 'true');
      assert.deepEqual(notifications, [[error.textContent, 'error']]);
    } else {
      assert.match(commitCard().textContent, /默认关闭/);
      assert.equal(button('关闭').attributes['aria-pressed'], 'true');
      await button('开启（默认）').fire('click');
      assert.deepEqual(JSON.parse(requests.at(-1).body), {auto_commit_main_after_deploy: true});
      assert.match(commitCard().textContent, /默认开启/);
      assert.deepEqual(notifications, [
        ['已关闭 全量部署后自动提交主干', 'ok'],
        ['已开启 全量部署后自动提交主干', 'ok'],
      ]);
    }
    tab.destroy();
  }
});
