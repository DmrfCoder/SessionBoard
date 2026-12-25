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
  get style() { assert.fail('unexpected inline style access'); }
  set style(value) { assert.fail('unexpected inline style assignment: ' + value); }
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
  showModal() { this.open = true; }
  close() { this.open = false; this.fire('close'); }
  querySelector(selector) { return this.findAll(matchesClass(selector.slice(1)))[0] || null; }
  querySelectorAll(selector) {
    if (selector === '[data-svg-preview-pending]') return this.findAll(node => Object.hasOwn(node.dataset, 'svgPreviewPending'));
    return this.findAll(matchesClass(selector.slice(1)));
  }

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
  const diskDialog = new Element('dialog');
  const diskBody = new Element('div');
  const elements = {'worktree-detail': detail, 'worktree-disk-confirm-modal': diskDialog, 'worktree-disk-body': diskBody};
  const requests = [];
  const context = vm.createContext({
    document,
    Option: function (text, value) {
      const option = new Element('option');
      option.textContent = text;
      option.value = value;
      return option;
    },
    $: id => elements[id] || null,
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
  return {context, detail, diskDialog, diskBody, requests};
}

const preflight = {
  ok: true,
  is_git_repo: true,
  default_enable_worktree: true,
  current_branch: 'main',
  branches: ['main', 'develop'],
};

test('enforced Git sessions without a saved preference default to isolated work', async () => {
  const pf = {...preflight, default_enable_worktree: false};
  const {context, requests} = setup(({url}) => reply(url.endsWith('/preflight') ? pf : {ok: true}));
  const create = new Element('div');
  const choice = context.updateWorktreeChoice(create, null, {cwd: '/repo', host: 'codex'});
  await choice.pending;
  const group = create.findAll(node => node.attributes.role === 'radiogroup')[0];
  const modes = group.findAll(node => node.type === 'radio');
  assert.deepEqual(modes.map(input => [input.value, input.checked]),
    [['worktree', true], ['readonly_main', false], ['direct', false]]);
  assert.equal(group.textContent, '隔离分支改码（默认）主仓只读问答（禁写）本次强制在主目录执行');
  assert.equal(create.findAll(wtControl('enable')).length, 0);
  assert.equal(create.findAll(wtControl('base'))[0].options.length, 2);
  assert.equal(create.findAll(wtControl('auto-merge'))[0].checked, true);
  assert.equal(create.findAll(wtControl('auto-deploy'))[0].checked, true);
  const launch = await context.worktreeLaunchChoice(choice);
  await context.createDraftThread({worktree: choice}, {host: 'codex'}, launch, () => true);
  assert.equal(requests.at(-1).body.worktree_mode, 'worktree');
  assert.equal(requests.at(-1).body.worktree_base_ref, 'main');
  assert.equal(requests.at(-1).body.worktree_auto_merge, true);
  assert.equal(requests.at(-1).body.worktree_auto_deploy, true);
});

test('read-only main choice carries from picker to draft and skips stale disk preflight and writer warnings', async () => {
  const pf = {...preflight, enforce_isolated_writes: true, force_confirm_low_disk: true, main_concurrency_warning: true};
  const {context, diskDialog, requests} = setup(({url}) => reply(url.endsWith('/preflight') ? pf : {ok: true}));
  const create = new Element('div');
  create.id = 'new-task-worktree';
  const choice = context.updateWorktreeChoice(create, null, {cwd: '/repo', host: 'codex'});
  await choice.pending;
  const radio = create.findAll(wtControl('readonly_main'))[0];
  radio.checked = true;
  radio.fire('change');

  const draft = new Element('div');
  context.updateWorktreeChoice(draft, choice, {cwd: '/repo', host: 'codex'});
  assert.equal(draft.findAll(wtControl('readonly_main'))[0].checked, true);
  assert.equal(draft.findAll(wtControl('worktree'))[0].checked, false);
  assert.match(draft.textContent, /直接读主仓，免建隔离目录，禁止写文件，不阻塞主干合回与部署/);
  for (const key of ['base', 'auto-merge', 'risk', 'switch']) assert.equal(draft.findAll(wtControl(key)).length, 0);
  assert.equal(draft.findAll(matchesClass('worktree-alert')).length, 0);
  choice.preflightAt = 0;
  const launch = await context.worktreeLaunchChoice(choice);
  await context.createDraftThread({worktree: choice}, {host: 'codex'}, launch, () => true);
  assert.equal(diskDialog.open, undefined);
  assert.equal(requests.length, 2);
  assert.deepEqual(requests.at(-1), {
    url: '/api/threads', method: 'POST', body: {host: 'codex', worktree_mode: 'readonly_main'},
  });
});

test('read-only main launch cannot retry as a writable launch after a disk conflict response', async () => {
  const {context, requests} = setup(() => reply({error: 'worktree_disk_confirm_required', preflight}, 409));
  await assert.rejects(context.createDraftThread({worktree: {}}, {host: 'codex'}, {worktree_mode: 'readonly_main'}, () => true),
    /worktree_disk_confirm_required/);
  assert.equal(requests.length, 1);
});

test('a host without read-only main support hides the option and submits the fallback Worktree', async () => {
  let pf = {...preflight, supports_main_readonly: true};
  const {context, requests} = setup(({url}) => reply(url.endsWith('/preflight') ? pf : {ok: true}));
  const create = new Element('div');
  const choice = context.updateWorktreeChoice(create, null, {cwd: '/repo', host: 'team'});
  await choice.pending;
  const radio = create.findAll(wtControl('readonly_main'))[0];
  radio.checked = true;
  radio.fire('change');

  pf = {...pf, supports_main_readonly: false};
  context.refreshWorktreeChoice(choice);
  const launch = await context.worktreeLaunchChoice(choice);
  assert.equal(create.findAll(wtControl('readonly_main')).length, 0);
  assert.equal(create.findAll(wtControl('worktree'))[0].checked, true);
  await context.createDraftThread({worktree: choice}, {host: 'team'}, launch, () => true);
  assert.equal(requests.at(-1).url, '/api/threads');
  assert.equal(requests.at(-1).body.worktree_mode, 'worktree');
});

test('isolated launch keeps the low-disk confirmation despite a saved main preference', async () => {
  const pf = {...preflight, enforce_isolated_writes: true, force_confirm_low_disk: true, repo_preference: 'direct_main'};
  const {context, diskDialog, diskBody} = setup(() => reply(pf));
  const choice = context.updateWorktreeChoice(new Element('div'), null, {cwd: '/repo', host: 'codex'});
  await choice.pending;
  const launch = context.worktreeLaunchChoice(choice);
  assert.equal(diskDialog.open, true);
  assert.match(diskBody.textContent, /仍需人工确认/);
  assert.match(diskBody.textContent, /直接在本目录执行推荐 · 立即启动，零额外检出空间/);
  diskBody.findAll(node => node.tagName === 'button' && node.textContent.startsWith('使用 Git Worktree 立即并行'))[0].fire('click');
  const result = await launch;
  assert.equal(result.worktree_mode, 'worktree');
  assert.equal(result.worktree_confirm_disk, true);
});

test('explicit direct mode carries to the draft and bypasses the large repo disk dialog', async () => {
  const pf = {...preflight, enforce_isolated_writes: true, needs_disk_confirm: true, force_confirm_low_disk: true};
  const {context, diskDialog, requests} = setup(({url}) => reply(url.endsWith('/preflight') ? pf : {ok: true}));
  const create = new Element('div');
  const choice = context.updateWorktreeChoice(create, null, {cwd: '/repo', host: 'team'});
  await choice.pending;
  const radio = create.findAll(wtControl('direct'))[0];
  radio.checked = true;
  radio.fire('change');

  const draft = new Element('div');
  context.updateWorktreeChoice(draft, choice, {cwd: '/repo', host: 'team'});
  assert.equal(draft.findAll(wtControl('direct'))[0].checked, true);
  assert.match(draft.textContent, /直接在主目录运行，不建隔离目录，可能与主干合回或其他会话冲突/);
  choice.preflightAt = 0;
  const launch = await context.worktreeLaunchChoice(choice);
  await context.createDraftThread({worktree: choice}, {host: 'team'}, launch, () => true);
  assert.equal(diskDialog.open, undefined);
  assert.equal(requests.length, 2);
  assert.deepEqual(requests.at(-1).body, {host: 'team', worktree_mode: 'direct'});
});

for (const [preference, mode] of [['direct_main', 'direct'], ['wait_main', 'wait_main']]) {
  test('enforced new sessions default to ' + preference + ' and can switch to isolated work', async () => {
    const pf = {...preflight, enforce_isolated_writes: true, repo_preference: preference, confirm_reasons: ['预计检出体积较大']};
    const {context, diskDialog} = setup(() => reply(pf));
    const create = new Element('div');
    const choice = context.updateWorktreeChoice(create, null, {cwd: '/repo', host: 'codex'});
    await choice.pending;
    assert.equal(create.findAll(wtControl(mode))[0].checked, true);
    assert.equal((await context.worktreeLaunchChoice(choice)).worktree_mode, mode);
    const isolated = create.findAll(wtControl('worktree'))[0];
    isolated.checked = true;
    isolated.fire('change');
    const launch = await context.worktreeLaunchChoice(choice);
    assert.equal(launch.worktree_mode, 'worktree');
    assert.equal(launch.worktree_remember_pref, undefined);
    assert.equal(diskDialog.open, undefined);
  });
}

for (const enforced of [true, false]) {
  for (const [active, index, label, caption, mode, preference] of [
    [[], 0, '直接在本目录执行', '推荐 · 立即启动，零额外检出空间', 'direct', 'direct_main'],
    [['peer'], 0, '等待现有会话完成后，在本目录执行', '推荐 · 零额外检出空间', 'wait_main', 'wait_main'],
    [['peer'], 2, '强制在本目录立即执行', '可能与活跃会话产生文件冲突', 'direct', 'direct_main'],
  ]) {
    test('disk dialog submits the remembered choice for ' + label + ' with enforcement ' + enforced, async () => {
      let pf = {...preflight, enforce_isolated_writes: enforced, active_main_sessions: active, needs_disk_confirm: true};
      const {context, diskBody, requests} = setup(({url}) => reply(url.endsWith('/preflight') ? pf : {ok: true}));
      const create = new Element('div');
      const choice = context.updateWorktreeChoice(create, null, {cwd: '/repo', host: 'codex'});
      await choice.pending;
      const launch = context.worktreeLaunchChoice(choice);
      const actions = diskBody.findAll(matchesClass('worktree-choices'))[0].children;
      assert.equal(actions.length, active.length ? 3 : 2);
      assert.equal(actions[index].textContent, label + caption);
      assert.equal(actions[index].className, index === 0 ? 'send' : 'subtle-button worktree-danger');
      const remember = diskBody.findAll(withText('label', '对本仓库记住偏好'))[0];
      remember.children[0].checked = true;
      actions[index].fire('click');
      await context.createDraftThread({worktree: choice}, {host: 'codex'}, await launch, () => true);
      assert.equal(requests.at(-1).body.worktree_mode, mode);
      assert.equal(requests.at(-1).body.worktree_remember_pref, preference);

      pf = {...pf, needs_disk_confirm: false, repo_preference: preference};
      const next = context.updateWorktreeChoice(new Element('div'), null, {cwd: '/repo', host: 'codex'});
      await next.pending;
      assert.equal((await context.worktreeLaunchChoice(next)).worktree_mode, mode);
    });
  }
}

test('wait promotion disk dialog only offers the Worktree action', async () => {
  const {context, diskBody} = setup(() => reply(preflight));
  const decision = context.showWorktreeDiskChoice({}, {...preflight, active_main_sessions: ['peer']}, true);
  const actions = diskBody.findAll(matchesClass('worktree-choices'))[0].children;
  assert.equal(actions.length, 1);
  assert.match(actions[0].textContent, /^使用 Git Worktree 立即并行/);
  assert.doesNotMatch(diskBody.textContent, /对本仓库记住偏好/);
  actions[0].fire('click');
  assert.equal((await decision).remember, false);
});

test('disabling isolation policy restores the optional Worktree checkbox and direct launch', async () => {
  const pf = {...preflight, enforce_isolated_writes: false};
  const {context, requests} = setup(({url}) => reply(url.endsWith('/preflight') ? pf : {ok: true}));
  const create = new Element('div');
  const choice = context.updateWorktreeChoice(create, null, {cwd: '/repo', host: 'codex'});
  await choice.pending;
  assert.match(create.textContent, /启用 Git Worktree 隔离/);
  assert.equal(create.findAll(node => node.type === 'radio').length, 0);
  const checkbox = create.findAll(wtControl('enable'))[0];
  assert.equal(checkbox.type, 'checkbox');
  assert.equal(checkbox.checked, true);
  checkbox.checked = false;
  checkbox.fire('change');
  const launch = await context.worktreeLaunchChoice(choice);
  await context.createDraftThread({worktree: choice}, {host: 'codex'}, launch, () => true);
  assert.deepEqual(requests.at(-1).body, {host: 'codex', worktree_mode: 'direct'});
});

test('non-Git targets and unsupported hosts keep their existing launch options', async () => {
  await Promise.all([
    {host: 'codex', pf: {...preflight, is_git_repo: false}, expected: undefined},
    {host: 'trae', pf: preflight, expected: 'direct'},
    {host: 'codex', pf: {...preflight, host_support: {supported: false}}, expected: 'direct'},
  ].map(async ({host, pf, expected}) => {
    const {context} = setup(() => reply({...pf, enforce_isolated_writes: true}));
    const create = new Element('div');
    const choice = context.updateWorktreeChoice(create, null, {cwd: '/repo', host});
    await choice.pending;
    assert.equal(create.findAll(node => node.type === 'radio').length, 0);
    assert.equal(create.findAll(wtControl('enable'))[0].disabled, true);
    assert.equal((await context.worktreeLaunchChoice(choice)).worktree_mode, expected);
  }));
});

test('legacy Worktree opt-out survives refresh and reaches POST /api/threads', async () => {
  let preflightReply = {...preflight, enforce_isolated_writes: false};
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
  preflightReply = {...preflightReply, repo_preference: 'wait_main'};
  const base = draft.findAll(wtControl('base'))[0];
  base.value = 'develop';
  base.fire('change');
  const waiting = await context.worktreeLaunchChoice(choice);
  await context.createDraftThread({worktree: choice}, {host: 'codex'}, waiting, () => true);
  assert.equal(draftCheckbox(), undefined);
  assert.equal(requests.at(-1).body.worktree_mode, 'wait_main');
  assert.equal(requests.at(-1).body.worktree_auto_merge, false);
  assert.equal(requests.at(-1).body.worktree_auto_deploy, true);
});

test('new choice uses the server default and retains an explicit override during forced preflight', async () => {
  const defaults = {...preflight, default_auto_merge_on_complete: false, default_auto_deploy_after_merge: false};
  const {context} = setup(() => reply(defaults));
  const create = new Element('div');
  const choice = context.updateWorktreeChoice(create, null, {cwd: '/repo', host: 'codex'});
  await choice.pending;
  const checkbox = create.findAll(wtControl('auto-merge'))[0];
  assert.equal(checkbox.checked, false);
  checkbox.checked = true;
  checkbox.fire('change');
  context.showWorktreeDiskChoice = async () => ({mode: 'worktree', confirmed: true});
  const deploy = create.findAll(wtControl('auto-deploy'))[0];
  assert.equal(deploy.checked, false);
  deploy.checked = true;
  deploy.fire('change');
  const launch = await context.worktreeLaunchChoice(choice, defaults);
  assert.equal(launch.worktree_auto_merge, true);
  assert.equal(launch.worktree_auto_deploy, true);
});

test('wait promotion carries the stored opt-out', async () => {
  const task = {session_id: 'queued', worktree_wait: {status: 'waiting', host: 'codex', worktree_auto_merge: false, worktree_auto_deploy: false}};
  const {context, requests} = setup(() => reply({ok: true, session_id: task.session_id}), task);
  context.renderWorktreeDetail(task);
  const state = vm.runInContext('worktreeDetailState', context);
  await context.promoteWorktreeWait(state);
  assert.deepEqual(requests[0], {
    url: '/api/sessions/queued/worktree/wait-promote',
    method: 'POST',
    body: {claude_trust_worktree: false, worktree_auto_merge: false, worktree_auto_deploy: false},
  });
  delete task.worktree_wait.worktree_auto_merge;
  delete task.worktree_wait.worktree_auto_deploy;
  await context.promoteWorktreeWait(state);
  assert.equal(Object.hasOwn(requests[1].body, 'worktree_auto_merge'), false);
  assert.equal(Object.hasOwn(requests[1].body, 'worktree_auto_deploy'), false);
});

test('main_readonly alone shows the detail badge and clears it when the flag or session changes', () => {
  const task = {session_id: 'question', main_readonly: true};
  const {context, detail, requests} = setup(() => reply({ok: true}), task);
  context.renderWorktreeDetail(task);
  assert.equal(detail.hidden, false);
  assert.equal(detail.textContent, '主仓只读问答（禁写）· 不阻塞主干集成');
  assert.equal(detail.findAll(matchesClass('worktree-main-readonly')).length, 1);
  assert.equal(detail.findAll(node => node.tagName === 'button').length, 0);
  assert.deepEqual(requests, []);

  context.renderWorktreeDetail({...task, main_readonly: false});
  assert.equal(detail.hidden, true);
  assert.equal(detail.textContent, '');
  context.renderWorktreeDetail(task);
  context.selected = 'another';
  context.renderWorktreeDetail({session_id: 'another'});
  assert.equal(detail.hidden, true);
  assert.equal(detail.textContent, '');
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

test('saving auto-merge immediately updates the auto-deploy title and accessible label', async () => {
  const task = {
    session_id: 'topbar-sync', status: 'completed', provider: 'codex',
    worktree: {managed_by_tower: true, status: 'active', auto_deploy_after_merge: true},
  };
  const {context, detail} = setup(({method, body}) =>
    reply(method === 'POST' ? {ok: true, worktree: body} : {ok: true}), task);
  const elements = {'worktree-detail': detail};
  for (const id of ['detail-head', 'composer-area', 'detail-title', 'detail-id', 'detail-status',
    'detail-usage', 'auto-deploy-toggle', 'open-app']) elements[id] = new Element('div');
  Object.assign(context, {
    $: id => elements[id] || null,
    taskStatusLabel: () => '已完成',
    usageText: () => '',
    renderComposer: () => {},
    pendingAutoDeployOverrides: new Map(),
    pendingTitleOverrides: new Map(),
    sessionMutationBusy: () => false,
    uiText: (_key, fallback) => fallback,
  });
  vm.runInContext(legacy('task-view.js'), context);
  context.showTask();
  const button = elements['auto-deploy-toggle'];
  assert.match(button.title, /允许模型在改动就绪时自动合回并部署，预览或暂缓时不触发/);
  const checkbox = detail.findAll(matchesClass('worktree-auto-merge-toggle'))[0].children[0];
  checkbox.checked = false;
  await checkbox.fire('change');
  assert.match(button.title, /手动合并时默认勾选部署/);
  assert.equal(button.attributes['aria-label'], button.title);
  assert.equal(button.attributes['aria-pressed'], 'true');
});

test('model-held changes stay unmerged with neutral feedback and usable manual actions', () => {
  const task = {session_id: 'held', status: 'completed', worktree: {
    managed_by_tower: true, status: 'merged',
    meta: {merged_commit: 'old-merge', merged_head: 'same-head'},
    auto_merge: {state: 'skipped', reason: 'model_held', merged_commit: 'old-merge'},
  }};
  const {context, detail} = setup(() => reply({ok: true}), task);
  const button = label => detail.findAll(withText('button', label))[0];
  for (const asJob of [false, true]) {
    task.worktree.latest_integration_job = asJob ? {
      ...task.worktree.auto_merge, job_id: 'held-job', meta: {reason: 'model_held'},
    } : null;
    for (const message of ['', '先预览，等确认后再合回']) {
      task.worktree.auto_merge.message = message;
      if (asJob) task.worktree.latest_integration_job.message = message;
      context.renderWorktreeDetail(task);
      assert.equal(context.worktreeIsMerged(task.worktree, {head_commit: 'same-head'},
        task.worktree.latest_integration_job || task.worktree.auto_merge,
        task.worktree.latest_integration_job), false);
      const hint = detail.findAll(node => node.attributes.role === 'status' &&
        node.textContent === (message || '改动暂留隔离分支（本轮未触发合回）'))[0];
      assert.ok(hint);
      assert.ok(matchesClass('worktree-hint')(hint));
      assert.equal(detail.findAll(matchesClass('worktree-auto-merge-success')).length, 0);
      for (const label of ['合并回主仓', '合回并部署']) {
        assert.equal(button(label).disabled, false);
        assert.equal(typeof button(label).listeners.click, 'function');
      }
      const toggle = detail.findAll(matchesClass('worktree-auto-merge-toggle'))[0];
      assert.equal(toggle.title, '开启后允许模型在代码改动就绪时自动合回主干；纯预览、问答或要求暂缓时留在隔离分支');
      assert.match(toggle.textContent, /完成后自动合回/);
    }
  }
  vm.runInContext("worktreeDetailState.notice='保存成功';drawWorktreeDetail(worktreeDetailState)", context);
  assert.doesNotMatch(detail.textContent, /先预览，等确认后再合回/);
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

function blockedIntegration(blocker, fields = {}) {
  const now = Date.now() / 1000;
  return {
    job_id: 'job-current', turn_key: 'turn-current', target_branch: 'main',
    state: 'blocked', blocker, created_at: now, updated_at: now,
    blocked_at: now - 12 * 60 - 30, meta: {}, ...fields,
  };
}

test('the newest job supersedes old no-changes and merge receipts and allows force merge after a gate failure', async () => {
  const task = {
    session_id: 'gate/session', status: 'completed', worktree: {
      managed_by_tower: true, status: 'merged', meta: {merged_head: 'old-head', merged_commit: 'old-merge'},
      auto_merge: {state: 'skipped', reason: 'no_changes', merged_commit: 'old-merge'},
      deferred_deploy: {requested: true}, deploy_handoff: {state: 'started', target_branch: 'old-branch'},
    },
  };
  const {context, detail, requests} = setup(({method}) => {
    if (method === 'GET') return reply({ok: true});
    const job = task.worktree.latest_integration_job;
    return reply({ok: true, record: {...task.worktree, latest_integration_job: {
      ...job, state: 'merged', blocker: null, updated_at: job.updated_at + 1,
    }, deploy_handoff: null, deferred_deploy: null}});
  }, task);
  const button = label => detail.findAll(withText('button', label))[0];
  for (const [blocker, reason] of [
    ['gate_timeout', '终验超时'], ['gate_rejected', '终验未通过'],
    ['turn_paused', '本轮已暂停'], ['turn_failed', '本轮执行失败'],
  ]) {
    task.worktree.latest_integration_job = blockedIntegration(blocker);
    context.renderWorktreeDetail(task);
    const banner = detail.findAll(matchesClass('worktree-auto-merge-blocked'))[0];
    assert.match(banner.textContent, new RegExp(reason));
    assert.match(banner.textContent, /已阻塞 12 分钟/);
    assert.doesNotMatch(detail.textContent, /已合回|已合入|本轮合回 .*后将|完成后将自动合回/);
    assert.equal(button('立即合回主干').disabled, false);
    assert.equal(button('跳过本轮').disabled, false);
    assert.equal(button('合回并部署'), undefined);
  }

  task.team = {enabled: true, status: 'paused_checkpoint', checkpoint: {kind: 'hop_limit_guard'}};
  task.worktree.latest_integration_job = blockedIntegration('turn_paused');
  context.renderWorktreeDetail(task);
  const pausedBanner = detail.findAll(matchesClass('worktree-auto-merge-blocked'))[0];
  assert.ok(matchesClass('worktree-lifecycle-neutral')(pausedBanner));
  assert.match(pausedBanner.textContent, /本轮已暂停，暂缓自动合回 main/);
  assert.match(pausedBanner.textContent, /放行并收尾后将恢复自动合回/);
  assert.doesNotMatch(pausedBanner.textContent, /受阻/);
  assert.doesNotMatch(detail.textContent, /已合回|已合入|本轮合回 .*后将|完成后将自动合回/);
  task.team = null;

  task.worktree.auto_merge = {state: 'merged', target_branch: 'old-branch'};
  task.worktree.latest_integration_job = blockedIntegration('gate_timeout');
  task.status = 'running';
  context.renderWorktreeDetail(task);
  assert.equal(button('立即合回主干').disabled, true);
  task.status = 'completed';
  context.renderWorktreeDetail(task);
  assert.match(detail.textContent, /自动合回 main 受阻。终验超时/);
  assert.doesNotMatch(detail.textContent, /已合回 old-branch/);
  await button('立即合回主干').fire('click');
  assert.deepEqual(requests.find(request => request.method === 'POST'), {
    url: '/api/sessions/gate%2Fsession/worktree/merge', method: 'POST',
    body: {force: true, commit_dirty: true, cleanup_after: false, target_branch: 'main'},
  });
  assert.match(detail.textContent, /已合回 main/);
  assert.equal(button('立即合回主干'), undefined);
  assert.equal(button('合并回主仓'), undefined);
});

test('a dirty main checkout exposes file count and wait time and acknowledges a preserved stash', async () => {
  const filename = '<img src=x onerror=alert(1)>.py';
  const ref = 'abcdef0123456789abcdef0123456789abcdef01';
  const job = blockedIntegration('main_repo_dirty', {
    blocked_at: Date.now() / 1000 - 2.25 * 3600,
    meta: {dirty_count: 12, dirty_files: [filename, 'a.py', 'b.py', 'c.py', 'd.py', 'e.py']},
  });
  const task = {session_id: 'dirty-main', worktree: {
    managed_by_tower: true, status: 'active', latest_integration_job: job,
  }};
  let respond;
  const {context, detail, requests} = setup(({method}) => method === 'POST'
    ? new Promise(resolve => { respond = resolve; }) : reply({ok: true}), task);
  const button = label => detail.findAll(withText('button', label))[0];
  context.renderWorktreeDetail(task);
  assert.match(detail.textContent, /主干有 12 个未提交文件/);
  assert.match(detail.textContent, /已阻塞 2 小时/);
  task.worktree.latest_integration_job = {...job, state: 'queued'};
  context.renderWorktreeDetail(task);
  assert.match(detail.textContent, /主干有 12 个未提交文件/);
  assert.match(detail.textContent, /已阻塞 2 小时/);
  assert.deepEqual(detail.findAll(node => node.tagName === 'li').map(node => node.textContent), [
    filename, 'a.py', 'b.py', 'c.py', 'd.py', '另有 7 个文件',
  ]);
  assert.equal(detail.findAll(node => node.tagName === 'img').length, 0);
  const stash = button('暂存主干改动并合回');
  const pending = stash.fire('click');
  assert.match(detail.textContent, /正在暂存主干改动并合回/);
  assert.equal(button('跳过本轮').disabled, true);
  await stash.fire('click');
  assert.deepEqual(requests.filter(request => request.method === 'POST'), [{
    url: '/api/sessions/dirty-main/worktree/merge', method: 'POST',
    body: {force: true, commit_dirty: true, cleanup_after: false, target_branch: 'main', stash_main: true},
  }]);
  respond(reply({ok: true, stash_preserved: true, stash_ref: ref, record: {
    ...task.worktree, latest_integration_job: {...job, state: 'merged', blocker: null,
      meta: {stash_preserved: true, stash_ref: ref}},
  }}));
  await pending;
  assert.equal(detail.textContent.match(/主干改动已安全保存在 git stash（abcdef01）/g).length, 1);
  assert.doesNotMatch(detail.textContent, new RegExp(ref));
  assert.equal(button('暂存主干改动并合回'), undefined);
});

test('conflict actions return work to the original session or skip the current job', async () => {
  const job = blockedIntegration('conflict_limit_reached', {meta: {conflict_files: ['src/a.py', 'src/b.py']}});
  const task = {session_id: 'original', worktree: {
    managed_by_tower: true, status: 'active', latest_integration_job: job,
  }};
  const {context, detail, requests} = setup(({url, method}) => {
    if (method === 'GET') return reply({ok: true});
    const next = url.endsWith('/resolve-conflict') ? {state: 'conflict_returning'} : {
      state: 'skipped', blocker: 'user_skipped', message: '已跳过本轮自动合回',
    };
    return reply({ok: true, worktree: {...task.worktree, latest_integration_job: {
      ...task.worktree.latest_integration_job, ...next,
    }}});
  }, task);
  const button = label => detail.findAll(withText('button', label))[0];
  context.renderWorktreeDetail(task);
  assert.match(detail.textContent, /已达到自动解冲突次数上限/);
  assert.deepEqual(detail.findAll(node => node.tagName === 'li').map(node => node.textContent), [
    '冲突文件 src/a.py', '冲突文件 src/b.py',
  ]);
  await button('让当前会话解冲突').fire('click');
  assert.match(detail.textContent, /检测到合并冲突，已退回当前隔离会话解冲突（主干队列未阻塞）/);
  assert.equal(button('让当前会话解冲突'), undefined);
  assert.equal(button('跳过本轮'), undefined);

  task.worktree.latest_integration_job = {...job, blocker: 'merge_conflict', updated_at: job.updated_at + 1};
  context.renderWorktreeDetail(task);
  assert.match(detail.textContent, /合并预检发现冲突/);
  await button('跳过本轮').fire('click');
  assert.match(detail.textContent, /已跳过本轮自动合回/);
  assert.doesNotMatch(detail.textContent, /合回 main 受阻/);
  assert.deepEqual(requests.filter(request => request.method === 'POST'), [
    {url: '/api/sessions/original/worktree/resolve-conflict', method: 'POST', body: {job_id: job.job_id}},
    {url: '/api/sessions/original/worktree/skip-integration', method: 'POST', body: {job_id: job.job_id}},
  ]);
});

test('status endpoint can supply a newer job and an active lease with a visible owner', async () => {
  const job = blockedIntegration('gate_rejected');
  const task = {session_id: 'status-only', worktree: {
    managed_by_tower: true, status: 'merged', latest_integration_job: {
      ...job, job_id: 'old-job', state: 'merged', created_at: job.created_at - 600,
    },
  }};
  const owner = {session_id: 'lease-owner', title: '正在发布的会话'};
  const lease = {holder_kind: 'deploy', holder_id: 'lease', owner_session_id: owner.session_id,
    expires_at: Date.now() / 1000 + 120};
  const {context, detail} = setup(() => reply({ok: true, status_detail: {status: 'merged'}, worktree: {
    latest_integration_job: job, repo_lease: lease,
  }}), task);
  const selections = [];
  context.select = (...args) => selections.push(args);
  context.tasks.push(owner);
  context.renderWorktreeDetail(task);
  await new Promise(resolve => setImmediate(resolve));
  assert.match(detail.textContent, /终验未通过/);
  assert.doesNotMatch(detail.textContent, /已合回/);
  assert.match(detail.textContent, /主干正在执行部署（占用会话「正在发布的会话」）/);
  detail.findAll(withText('button', '查看占用会话'))[0].fire('click');
  assert.deepEqual(selections, [[owner.session_id, true]]);

  task.worktree.latest_integration_job = {...task.worktree.latest_integration_job, updated_at: job.updated_at + 1};
  context.renderWorktreeDetail(task);
  assert.match(detail.textContent, /终验未通过/);
  assert.doesNotMatch(detail.textContent, /已合回/);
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

  task.worktree.latest_integration_job = blockedIntegration(null, {
    state: 'skipped', meta: {reason: 'no_changes'}, target_branch: 'release/current',
    head_commit: 'worktree-head', merged_commit: 'main-head',
  });
  await render();
  assert.equal(detail.findAll(matchesClass('worktree-auto-merge-success'))[0].textContent, '已合回 release/current');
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

test('deployment events show remote sync receipts and whether the post-deploy commit was pushed', () => {
  const {context} = setup(() => reply({ok: true}), {session_id: 'parent'});
  vm.runInContext(legacy('messages.js'), context);
  const event = {batch_id: 'batch', batch_seq: 1, event_state: 'completed'};
  const syncReceipt = pre_deploy_sync => context.worktreeDeployEventNode({...event, pre_deploy_sync})
    .querySelector('.worktree-pre-deploy-sync');
  for (const [receipt, message, role] of [
    [{state: 'synced', message: '已合并并推送上游'}, '已合并并推送上游', undefined],
    [{state: 'pushed'}, '部署前已推送远端', undefined],
    [{state: 'up_to_date'}, '部署前已与远端对齐', undefined],
    [{state: 'blocked', message: '合并冲突 <请检查>'}, '合并冲突 <请检查>', 'alert'],
    [{state: 'skipped', reason: 'no_upstream'}, '已跳过部署前远端同步', undefined],
  ]) {
    const node = syncReceipt(receipt);
    assert.equal(node.textContent, message);
    assert.equal(node.attributes.role, role);
  }
  assert.ok(!syncReceipt({state: 'skipped', reason: 'disabled', message: '已关闭'}));
  assert.ok(!syncReceipt(undefined));
  const postCommit = {state: 'committed', branch: 'main', commit: '1234567890abcdef'};
  assert.match(context.worktreePostDeployCommit({...postCommit, pushed: true}).textContent, /12345678，已推送远端/);
  assert.match(context.worktreePostDeployCommit(postCommit).textContent, /12345678，未自动推送远端/);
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
  for (const [requested, enabled, checked] of [[true, false, true], [false, undefined, true], [true, false, false], [false, false, false], [false, true, false]]) {
    const task = {
      session_id: 'merge-dialog',
      worktree: {managed_by_tower: true, status: 'active', auto_deploy_after_merge: enabled, deferred_deploy: {requested}},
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
    assert.equal(checkbox.checked, requested || enabled !== false);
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
    const deployCard = root.findAll(node => node.dataset.section === 'worktree-auto-deploy')[0];
    assert.equal(root.children.indexOf(deployCard), root.children.indexOf(mergeCard()) + 1);
    assert.equal(root.children.indexOf(commitCard()), root.children.indexOf(deployCard) + 1);
    assert.ok(commitCard().findAll(withText('h4', '全量部署后自动提交主干'))[0]);
    assert.match(commitCard().textContent, /默认开启.*开启远端同步时自动推送，关闭时仅保留本地提交/);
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

test('global auto-deploy defaults to on and saves independently from auto-merge', async () => {
  const {createHostsTab} = await import('../web/src/settings/hosts-tab.js');
  const root = new Element('div');
  const settings = {auto_merge_on_complete: false};
  const writes = [];
  const net = {
    async request(url, options) {
      if (url === '/api/worktrees/settings') {
        assert.equal(options.method, 'POST');
        writes.push(JSON.parse(options.body));
        Object.assign(settings, writes.at(-1));
      }
      return reply({ok: true, settings});
    },
  };
  const tab = createHostsTab({net, doc: document, isRelay: false});
  await tab.mount(root);
  const card = section => root.findAll(node => node.dataset.section === section)[0];
  const button = label => card('worktree-auto-deploy').findAll(withText('button', label))[0];
  assert.match(card('worktree-auto-deploy').textContent, /合回后默认自动部署/);
  for (const section of ['worktree-auto-merge', 'worktree-auto-deploy']) {
    assert.match(card(section).textContent, /授权模型.*自主决定/);
    assert.match(card(section).textContent, /纯问答、Demo 预览或要求暂缓时留在隔离分支，不触发合回或部署/);
    assert.match(card(section).textContent, /关闭时一律手动/);
  }
  assert.equal(button('开启（默认）').attributes['aria-pressed'], 'true');
  await button('关闭').fire('click');
  assert.deepEqual(writes, [{auto_deploy_after_merge: false}]);
  assert.equal(button('关闭').attributes['aria-pressed'], 'true');
  assert.match(card('worktree-auto-merge').textContent, /默认关闭/);
  tab.destroy();
});

test('pre-deploy sync defaults to on, saves independently, and rolls back a denied relay change', async () => {
  const {createHostsTab} = await import('../web/src/settings/hosts-tab.js');
  for (const isRelay of [false, true]) {
    const root = new Element('div');
    const writes = [];
    const settings = {auto_merge_on_complete: false, auto_commit_main_after_deploy: false};
    const net = {
      async request(url, options) {
        if (url === '/api/worktrees/settings') {
          assert.equal(options.method, 'POST');
          writes.push(JSON.parse(options.body));
          if (isRelay) return reply({ok: false, error: 'remote_cap'}, 403);
          Object.assign(settings, writes.at(-1));
        }
        return reply({ok: true, settings});
      },
    };
    const tab = createHostsTab({net, doc: document, isRelay});
    await tab.mount(root);
    const card = section => root.findAll(node => node.dataset.section === section)[0];
    const commitCard = () => card('worktree-auto-commit-deploy');
    const syncCard = () => card('worktree-sync-remote-deploy');
    const button = label => syncCard().findAll(withText('button', label))[0];
    assert.equal(root.children.indexOf(syncCard()), root.children.indexOf(commitCard()) + 1);
    assert.ok(syncCard().findAll(withText('h4', '部署前同步并推送远端'))[0]);
    assert.equal(button('开启（默认）').attributes['aria-pressed'], 'true');
    await button('关闭').fire('click');
    assert.deepEqual(writes, [{sync_remote_before_deploy: false}]);
    assert.match(commitCard().textContent, /默认关闭/);
    assert.match(card('worktree-auto-merge').textContent, /默认关闭/);
    if (isRelay) {
      const error = syncCard().findAll(node => node.attributes.role === 'alert')[0];
      assert.match(error.textContent, /当前设备无权修改全局 Worktree 设置/);
    } else {
      assert.equal(button('关闭').attributes['aria-pressed'], 'true');
      await button('开启（默认）').fire('click');
      assert.deepEqual(writes.at(-1), {sync_remote_before_deploy: true});
    }
    assert.equal(button('开启（默认）').attributes['aria-pressed'], 'true');
    tab.destroy();
  }
});

test('host settings save enforced isolation independently and roll back a denied remote change', async () => {
  const {createHostsTab} = await import('../web/src/settings/hosts-tab.js');
  for (const isRelay of [false, true]) {
    const root = new Element('div');
    const requests = [];
    const settings = {auto_merge_on_complete: false, auto_commit_main_after_deploy: false};
    if (isRelay) settings.enforce_isolated_writes = true;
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
    const tab = createHostsTab({net, doc: document, isRelay});
    await tab.mount(root);
    const card = () => root.findAll(node => node.dataset.section === 'worktree-enforce-isolated-writes')[0];
    const button = label => card().findAll(withText('button', label))[0];
    assert.ok(card().findAll(withText('h4', '业务改码默认强制隔离分支'))[0]);
    assert.equal(button('开启（默认）').attributes['aria-pressed'], 'true');
    await button('关闭').fire('click');
    assert.equal(requests.at(-1).url, '/api/worktrees/settings');
    assert.equal(requests.at(-1).method, 'POST');
    assert.deepEqual(JSON.parse(requests.at(-1).body), {enforce_isolated_writes: false});
    assert.equal(settings.auto_merge_on_complete, false);
    assert.equal(settings.auto_commit_main_after_deploy, false);
    if (isRelay) {
      assert.match(card().textContent, /当前设备无权修改全局 Worktree 设置/);
      assert.equal(button('开启（默认）').attributes['aria-pressed'], 'true');
    } else {
      assert.equal(button('关闭').attributes['aria-pressed'], 'true');
      await button('开启（默认）').fire('click');
      assert.deepEqual(JSON.parse(requests.at(-1).body), {enforce_isolated_writes: true});
      assert.equal(button('开启（默认）').attributes['aria-pressed'], 'true');
    }
    tab.destroy();
  }
});

test('integrator overview shows repository state and submits deploy and retry through the dedicated endpoint', async () => {
  const info = {
    status: 'idle', target_branch: 'main', pending_merge_count: 2, pending_deploy_count: 3,
    last_deployed_commit: '1234567890abcdef',
  };
  const task = {session_id: 'integrator', is_repo_integrator: true, integrator: info};
  const {context, detail, requests} = setup(() => reply({ok: true}), task);
  const button = label => detail.findAll(withText('button', label))[0];
  context.renderWorktreeDetail(task);
  assert.match(detail.textContent, /集成与发布总览.*目标分支main.*待合回2.*待部署3.*最新已部署提交12345678.*当前租约空闲.*最近批次暂无/);
  await button('立即部署主干').fire('click');
  assert.match(detail.textContent, /已提交主干部署请求/);
  assert.deepEqual(requests, [{
    url: '/api/sessions/integrator/worktree/integrator-deploy', method: 'POST', body: {},
  }]);

  info.latest_batch = {batch_id: 'batch-2', batch_seq: 2, state: 'blocked'};
  info.status = 'blocked';
  info.repo_lease = {holder_kind: 'merge', expires_at: Date.now() / 1000 + 60};
  context.renderWorktreeDetail(task);
  assert.match(detail.textContent, /当前租约合回占用.*最近批次第 2 批部署受阻/);
  info.pending = true;
  context.renderWorktreeDetail(task);
  assert.equal(button('重试第 2 批部署').disabled, true);
  assert.equal(button('立即部署主干').disabled, true);
  info.pending = false;
  context.renderWorktreeDetail(task);
  await button('重试第 2 批部署').fire('click');
  assert.deepEqual(requests[1], {
    url: '/api/sessions/integrator/worktree/integrator-deploy', method: 'POST', body: {batch_id: 'batch-2'},
  });
  await button('立即部署主干').fire('click');
  assert.deepEqual(requests[2], {
    url: '/api/sessions/integrator/worktree/integrator-deploy', method: 'POST', body: {retry: false},
  });
  info.status = 'deploying';
  info.active_batch = {batch_id: 'batch-3', batch_seq: 3, state: 'started', batch_size: 3};
  context.renderWorktreeDetail(task);
  assert.match(detail.textContent, /最近批次第 3 批发布中/);
  assert.equal(detail.findAll(node => node.tagName === 'button').length, 0);
});

test('blocked overview sends all recovery actions and follows the original deployment after troubleshooting', async () => {
  const error = 'fatal: <img src=x onerror=alert(1)>\nremote rejected';
  const info = {status: 'blocked', latest_batch: {
    batch_id: 'publish-14', batch_seq: 14, state: 'blocked', message: '部署前推送远端失败',
    pre_deploy_sync: {state: 'blocked', error_detail: error},
  }};
  const task = {session_id: 'integrator', is_repo_integrator: true, integrator: info};
  const {context, detail, requests} = setup(() => reply({ok: true}, 202), task);
  const buttons = () => detail.findAll(node => node.tagName === 'button');
  const actions = [
    ['让 Agent 排查并修复', 'integrator-troubleshoot', {batch_id: 'publish-14'}],
    ['重试第 14 批部署', 'integrator-deploy', {batch_id: 'publish-14'}],
    ['仅本次跳过同步并部署', 'integrator-deploy', {batch_id: 'publish-14', skip_remote_sync: true}],
    ['立即部署主干', 'integrator-deploy', {retry: false}],
    ['解除受阻', 'integrator-dismiss-blocker', {batch_id: 'publish-14'}],
  ];
  context.renderWorktreeDetail(task);
  assert.deepEqual(buttons().map(node => node.textContent), actions.map(([label]) => label));
  assert.ok(matchesClass('worktree-action-primary')(buttons()[0]));
  assert.match(detail.textContent, /部署前推送远端失败/);
  const details = detail.querySelector('.worktree-error-details');
  assert.equal(details.tagName, 'details');
  assert.ok(!details.open);
  assert.equal(details.firstChild.textContent, '查看报错详情');
  assert.equal(details.querySelector('.worktree-error-pre').textContent, error);
  assert.equal(details.findAll(node => node.tagName === 'img').length, 0);
  for (const [label] of actions) await buttons().find(withText('button', label)).fire('click');
  assert.deepEqual(requests, actions.map(([, endpoint, body]) => ({
    url: '/api/sessions/integrator/worktree/' + endpoint, method: 'POST', body,
  })));

  info.blocked_batch = info.latest_batch;
  info.latest_batch = info.latest_troubleshoot_batch = {
    batch_id: 'troubleshoot', batch_seq: 15, kind: 'troubleshoot', state: 'settled', target_batch_id: 'publish-14',
  };
  context.renderWorktreeDetail(task);
  assert.match(detail.textContent, /最近批次排查已完成/);
  assert.match(detail.textContent, /排查回合已完成，可重试第 14 批部署或解除受阻/);
  assert.deepEqual(buttons().map(node => node.textContent), actions.map(([label]) => label));
  assert.equal(context.worktreeIntegratorSubtitle(info), '第 14 批部署受阻');
  delete info.blocked_batch.pre_deploy_sync;
  info.blocked_batch.error_detail = '主仓检查失败';
  context.renderWorktreeDetail(task);
  assert.equal(buttons().some(withText('button', '仅本次跳过同步并部署')), false);
  assert.equal(detail.querySelector('.worktree-error-pre').textContent, '主仓检查失败');
});

test('deferred local install renders waiting stage and re-renders on status transition', () => {
  const info = {
    status: 'blocked',
    latest_batch: {
      batch_id: 'batch-16', batch_seq: 16, state: 'blocked',
      message: '本机安装待空闲生效：已挂后台等待在途协同会话空闲后自动安装（PID 1234）',
      deferred_install: {status: 'waiting', pid: 1234},
    },
  };
  const task = {session_id: 'integrator', is_repo_integrator: true, integrator: info};
  const {context, detail} = setup(() => reply({ok: true}), task);
  context.renderWorktreeDetail(task);
  assert.equal(context.worktreeBatchStage(info.latest_batch), '待空闲安装');
  assert.equal(context.worktreeIntegratorSubtitle(info), '第 16 批待空闲安装');
  assert.match(detail.textContent, /最近批次第 16 批待空闲安装/);
  assert.doesNotMatch(detail.textContent, /最近批次第 16 批已发布/);

  info.latest_batch = {
    ...info.latest_batch,
    message: '本机后台空闲安装进程已退出但未完成生效，当前仍运行旧版',
    deferred_install: {status: 'failed', pid: 1234},
  };
  context.renderWorktreeDetail(task);
  assert.equal(context.worktreeBatchStage(info.latest_batch), '部署受阻');
  assert.match(detail.textContent, /最近批次第 16 批部署受阻/);
  assert.match(detail.textContent, /进程已退出/);
});

test('queued recovery shows the changing blocker and allows cancellation in both blocked and idle states', async () => {
  const info = {status: 'blocked', pending: true, pending_kind: 'troubleshoot',
    latest_batch: {batch_id: 'publish-14', batch_seq: 14, state: 'blocked'},
    queue_blocker: {reason: 'main_repo_dirty', dirty_files: ['local.log', {path: '<local>.txt'}], dirty_count: 3},
  };
  const task = {session_id: 'integrator', is_repo_integrator: true, integrator: info};
  const {context, detail, requests} = setup(() => reply({ok: true}), task);
  const buttons = () => detail.findAll(node => node.tagName === 'button');
  const cancel = () => buttons().find(withText('button', '取消排队'));
  context.renderWorktreeDetail(task);
  assert.equal(context.worktreeIntegratorSubtitle(info), '排查已排队');
  assert.match(detail.textContent, /排查已排队 · 主仓有未提交的改动/);
  assert.match(detail.textContent, /共 3 个未提交的文件/);
  assert.deepEqual(detail.findAll(node => node.tagName === 'li').map(node => node.textContent), ['local.log', '<local>.txt']);
  assert.deepEqual(buttons().filter(node => !node.disabled).map(node => node.textContent), ['取消排队']);
  await cancel().fire('click');
  assert.deepEqual(requests[0], {url: '/api/sessions/integrator/worktree/integrator-cancel-queue', method: 'POST', body: {}});
  info.queue_blocker = {reason: 'main_checkout_busy', message: '主仓会话尚未结束', busy_sessions: [{title: '维护会话'}]};
  context.renderWorktreeDetail(task);
  assert.match(detail.textContent, /主仓会话尚未结束维护会话/);
  info.status = 'idle';
  info.pending_kind = 'deploy';
  info.queue_blocker = {reason: 'main_operation_in_progress', operation: 'rebase'};
  context.renderWorktreeDetail(task);
  assert.match(detail.textContent, /主干部署已排队 · 主仓有未完成的 Git 操作rebase/);
  assert.equal(cancel().disabled, false);
  assert.equal(buttons().find(withText('button', '立即部署主干')).disabled, true);
});

test('automatic deployment shows why it is waiting without offering to cancel a manual request', () => {
  const info = {status: 'idle', pending: false, pending_deploy_count: 1, queue_blocker: {
    reason: 'main_repo_dirty', dirty_files: [{path: 'local.log'}], busy_sessions: [{title: '维护会话'}],
  }};
  const task = {session_id: 'integrator', is_repo_integrator: true, integrator: info};
  const {context, detail} = setup(() => reply({ok: true}), task);
  const notice = () => detail.querySelector('.worktree-integrator-notice');
  const cancel = () => detail.findAll(withText('button', '取消排队'));
  context.renderWorktreeDetail(task);
  assert.match(notice()?.textContent ?? '', /待部署等待主仓就绪 · 主仓有未提交的改动/);
  assert.deepEqual(notice().findAll(node => node.tagName === 'li').map(node => node.textContent),
    ['local.log', '维护会话']);
  assert.equal(cancel().length, 0);

  info.pending = true;
  context.renderWorktreeDetail(task);
  assert.match(notice().textContent, /主干部署已排队 · 主仓有未提交的改动/);
  assert.equal(cancel().length, 1);
  assert.equal(cancel()[0].disabled, false);

  info.pending = false;
  info.status = 'deploying';
  context.renderWorktreeDetail(task);
  assert.equal(notice(), null);
});

test('business session shows batch progress and keeps the merged badge when deployment is blocked', () => {
  const handoff = {integrator_session_id: 'integrator', batch_id: 'batch-4', batch_seq: 4, batch_size: 5};
  const task = {session_id: 'source', worktree: {status: 'merged', managed_by_tower: true, deploy_handoff: handoff}};
  const {context, detail} = setup(() => reply({ok: true}), task);
  const jumps = [];
  context.openWorktreeBatch = (...args) => jumps.push(args);
  for (const [state, label] of [
    ['queued', '已合回主干 · 等待统一部署'],
    ['started', '已合回主干 · 正在「集成与发布」第 4 批统一部署（含 5 笔改动）'],
    ['settled', '已合回并随第 4 批发布上线'],
    ['blocked', '代码已合回 · 第 4 批主干部署受阻'],
    ['dismissed', '代码已合回 · 第 4 批部署受阻已解除'],
  ]) {
    handoff.state = state;
    context.renderWorktreeDetail(task);
    assert.ok(detail.textContent.includes(label));
    assert.ok(matchesClass('worktree-auto-merge-success')(detail.querySelector('.worktree-auto-merge-result')));
    assert.equal(detail.findAll(withText('button', '重试主干部署')).length, 0);
    detail.findAll(withText('button', '打开集成与发布'))[0].fire('click');
  }
  assert.deepEqual(jumps, Array(5).fill(['integrator', 'batch-4', 4]));
});

test('integrator timeline keeps merge records and batch milestones visible while folding child steps', () => {
  const task = {session_id: 'integrator', is_repo_integrator: true};
  const {context} = setup(() => reply({ok: true}), task);
  const messages = new Element('div');
  Object.assign(context, {
    messages, messageNodes: new Map(), finalOnly: true, selectedProvider: () => 'codex',
    conversationScroller: {beforeRender() {}, afterRender() {}}, optimisticItems: () => [],
    navigateToTask: id => { assert.equal(id, 'integrator'); },
    renderMarkdown: (node, text) => { node.textContent = text; },
  });
  vm.runInContext(['i18n.js', 'messages.js', 'conversation.js'].map(legacy).join('\n'), context);
  const source = {title: '<img src=x>', branch_name: 'tower/fix', merged_commit: '123456789a'};
  const event = {kind: 'worktree_integration_event', role: 'event', source_title: source.title,
    branch_name: source.branch_name, merged_commit: source.merged_commit, target_branch: 'main',
    text: '程序自动合回主干'};
  const batch = (seq, state) => ({role: 'event', kind: 'worktree_deploy_event',
    batch_id: 'batch-' + seq, batch_seq: seq, batch_size: 1, source_sessions: [source],
    target_branch: 'main', target_commit: 'abcdef012345', event_state: state});
  const child = (seq, text) => ({role: 'assistant', phase: 'commentary', text,
    worktree_deploy_child: true, worktree_deploy_session_id: 'run-' + seq,
    batch_id: 'batch-' + seq, batch_seq: seq});
  context.serverMessages = [
    event, batch(1, 'settled'), child(1, '第一批构建'), batch(2, 'running'), child(2, '第二批构建'),
  ];
  context.renderConversation();
  const [merge, first, firstProcess, second, secondProcess] = messages.children;
  assert.equal(merge.querySelector('.worktree-event-kicker').textContent, '已合回主干');
  assert.equal(merge.querySelector('.worktree-change-ref').textContent, 'main · 12345678');
  assert.equal(merge.querySelector('.worktree-change-summary').textContent, '<img src=x>');
  assert.match(merge.querySelector('.worktree-change-details').textContent, /tower\/fix → main/);
  assert.equal(first.querySelector('.worktree-event-kicker').textContent, '第 1 批已发布（含 1 笔改动）');
  assert.equal(first.querySelector('.worktree-change-ref').textContent, '目标分支 main · abcdef01');
  assert.equal(first.querySelector('.worktree-change-summary').textContent, '<img src=x>');
  assert.match(first.querySelector('.worktree-change-details').textContent, /tower\/fix → main/);
  assert.match(second.textContent, /第 2 批发布中/);
  assert.equal(firstProcess.firstChild.textContent, '第 1 批部署过程');
  assert.equal(firstProcess.open, false);
  assert.match(firstProcess.textContent, /第一批构建/);
  assert.equal(secondProcess.firstChild.textContent, '第 2 批部署过程');
  assert.match(secondProcess.textContent, /第二批构建/);
  assert.equal(messages.findAll(node => node.tagName === 'img').length, 0);
  let scrolled = false;
  first.scrollIntoView = () => { scrolled = true; };
  context.openWorktreeBatch('integrator', 'batch-1', 1);
  context.renderConversation();
  assert.equal(scrolled, true);
});

test('troubleshooting keeps the user instruction and final reply outside the labeled process fold', () => {
  const task = {session_id: 'integrator', is_repo_integrator: true};
  const {context} = setup(() => reply({ok: true}), task);
  const messages = new Element('div');
  Object.assign(context, {
    messages, messageNodes: new Map(), finalOnly: true, selectedProvider: () => 'codex',
    conversationScroller: {beforeRender() {}, afterRender() {}}, optimisticItems: () => [],
    assistantLabel: (label, host) => { label.textContent = host; },
    renderMarkdown: (node, text) => { node.textContent = text; },
  });
  vm.runInContext(['i18n.js', 'messages.js', 'conversation.js'].map(legacy).join('\n'), context);
  const batch = {batch_id: 'troubleshoot-15', batch_seq: 15, batch_kind: 'troubleshoot'};
  const child = {...batch, worktree_deploy_child: true, worktree_deploy_session_id: 'run-15',
    worktree_deploy_branch: 'main'};
  context.serverMessages = [
    {...batch, role: 'event', kind: 'worktree_deploy_event', event_state: 'running', target_batch_seq: 14},
    {...child, role: 'user', text: '请检查远端推送失败原因'},
    {...child, role: 'assistant', phase: 'commentary', text: '正在检查 Git 状态'},
    {...child, role: 'assistant', phase: 'final_answer', text: '已修复推送失败原因'},
  ];
  context.renderConversation();
  assert.equal(messages.children.length, 4);
  const [milestone, instruction, process, conclusion] = messages.children;
  assert.match(milestone.textContent, /受阻排查与修复 · 排查中/);
  assert.ok(matchesClass('user')(instruction));
  assert.match(instruction.textContent, /请检查远端推送失败原因/);
  assert.equal(messages.querySelector('.worktree-deploy-process'), process);
  assert.equal(process.open, false);
  assert.equal(process.firstChild.textContent, '排查过程');
  assert.match(process.textContent, /正在检查 Git 状态/);
  assert.doesNotMatch(process.textContent, /请检查远端推送失败原因|已修复推送失败原因/);
  assert.match(conclusion.textContent, /已修复推送失败原因/);
  assert.equal(conclusion.querySelector('.worktree-deploy-reply-badge').textContent, '主仓排查 · main');
});

function setupWorktreeCards(tasks = []) {
  const {context} = setup(() => reply({ok: true}));
  const jumps = [];
  Object.assign(context, {tasks, navigateToTask: sid => jumps.push(sid)});
  vm.runInContext(legacy('messages.js'), context);
  return {context, jumps};
}

test('troubleshooting milestones and dismissed blockers render with their own states and literal errors', () => {
  const {context} = setupWorktreeCards();
  const error = '<script>git failure</script>';
  for (const [eventState, label, tone] of [
    ['queued', '排查已排队', 'worktree-lifecycle-neutral'],
    ['running', '排查中', 'worktree-lifecycle-neutral'],
    ['completed', '排查已完成', 'worktree-auto-merge-success'],
    ['blocked', '排查受阻', 'worktree-alert'],
  ]) {
    const card = context.worktreeDeployEventNode({batch_kind: 'troubleshoot', batch_seq: 15, batch_size: 0,
      event_state: eventState, target_batch_seq: 14});
    assert.match(card.textContent, new RegExp('受阻排查与修复 · ' + label + '针对第 14 批'));
    assert.doesNotMatch(card.textContent, /0 笔|已发布|第 15 批/);
    assert.ok(matchesClass(tone)(card));
    if (eventState === 'blocked') assert.equal(matchesClass('worktree-lifecycle-neutral')(card), false);
  }
  const deploy = context.worktreeDeployEventNode({batch_seq: 14, event_state: 'blocked', error_detail: error,
    pre_deploy_sync: {state: 'skipped', reason: 'manual_skip_once', error_detail: error},
    post_deploy_commit: {state: 'blocked', error_detail: 'push failed'},
  });
  assert.match(deploy.textContent, /已按本次操作跳过部署前远端同步/);
  const details = deploy.querySelector('.worktree-error-details');
  assert.ok(!details.open);
  assert.equal(details.firstChild.textContent, '查看报错详情');
  assert.equal(details.querySelector('.worktree-error-pre').textContent, error + '\n\npush failed');
  assert.equal(details.findAll(node => node.tagName === 'script').length, 0);
  const dismissed = context.worktreeIntegrationEventNode({event_kind: 'blocker_dismissed', text: '第 14 批部署受阻已解除'});
  assert.ok(matchesClass('worktree-lifecycle-neutral')(dismissed));
  assert.equal(matchesClass('worktree-auto-merge-success')(dismissed), false);
  assert.match(dismissed.textContent, /第 14 批部署受阻已解除/);
  assert.doesNotMatch(dismissed.textContent, /已合回主干/);
});

test('integrator composer handles input, queue, stop and guest read-only states', async () => {
  const info = {status: 'idle'};
  const task = {session_id: 'integrator', provider: 'codex', status: 'completed', is_repo_integrator: true, integrator: info};
  const {context, requests} = setup(() => reply({ok: true, status: 'stopped'}), task);
  const elements = new Map();
  const $ = id => {
    if (!elements.has(id)) elements.set(id, new Element('div'));
    return elements.get(id);
  };
  Object.assign(context, {$, draft: null, followup: null, interruptNotice: '',
    document: {...document, createTextNode: content => Object.assign(new Element('#text'), {textContent: content})},
    hostIcon: () => new Element('svg'), providerName: () => 'Codex', showTask: () => context.renderComposer(task),
  });
  vm.runInContext(['approval.js', 'composer.js'].map(legacy).join('\n'), context);
  context.renderComposer(task);
  assert.match($('prompt').placeholder, /主仓排查、清理或维护/);
  assert.equal($('prompt').disabled, false);
  assert.equal($('send').disabled, false);
  for (const id of ['open-app', 'copy-screen', 'photo-picker']) assert.equal($(id).hidden, true);
  assert.equal($('photo-picker').disabled, true);
  assert.equal($('photo-input').disabled, true);
  const pasted = [];
  for (const types of [['image/png'], ['image/png', 'text/plain']]) {
    context.blockIntegratorImagePaste({clipboardData: {items: [{kind: 'file', type: 'image/png'}], types},
      stopImmediatePropagation: () => pasted.push('stop'), preventDefault: () => pasted.push('prevent')});
  }
  assert.deepEqual(pasted, ['stop', 'prevent', 'stop']);

  info.status = 'blocked';
  context.renderComposer(task);
  assert.match($('prompt').placeholder, /结合受阻上下文/);
  assert.match($('followup-state').textContent, /受控启动排查\/修复回合/);
  assert.equal($('send').disabled, false);
  Object.assign(info, {pending: true, pending_kind: 'troubleshoot'});
  context.renderComposer(task);
  assert.match($('prompt').placeholder, /排查请求.*取消排队/);
  assert.match($('followup-state').textContent, /取消排队/);
  assert.ok($('prompt').disabled && $('send').disabled);

  Object.assign(info, {status: 'deploying', pending: false, active_batch: {kind: 'troubleshoot'}});
  $('prompt').value = '还未发送的草稿';
  context.renderComposer(task);
  assert.match($('prompt').placeholder, /正在执行排查回合/);
  assert.equal($('prompt').disabled, true);
  assert.equal($('send').disabled, false);
  assert.equal($('send').dataset.mode, 'interrupt');
  assert.ok(matchesClass('stop-mode')($('send')));
  await context.interruptCurrent();
  assert.deepEqual(requests[0], {url: '/api/sessions/integrator/interrupt', method: 'POST', body: {}});
  assert.equal($('prompt').value, '还未发送的草稿');

  context.isShareGuest = () => true;
  context.shareGuestInfo = () => ({mode: 'chat'});
  context.renderComposer(task);
  assert.equal($('composer-card').hidden, true);
  assert.equal($('share-readonly-footer').hidden, false);

  context.isShareGuest = () => false;
  context.interruptNotice = '';
  Object.assign(info, {status: 'deploying', pending: false, active_batch: {kind: 'deploy'}});
  context.questionGroups = [{id: 'q-1', questions: [{id: 'q0', question: '请选择', options: ['A']}]}];
  context.isQuestionDismissed = () => false;
  context.renderComposer(task);
  assert.match($('followup-state').textContent, /上方问题卡片/);
  assert.equal($('reopen-question-btn').hidden, true);

  context.isQuestionDismissed = () => true;
  context.renderComposer(task);
  assert.match($('followup-state').textContent, /重新展开作答/);
  assert.equal($('reopen-question-btn').hidden, false);
  assert.equal($('reopen-question-btn').dataset.mode, 'reopen');

  context.questionGroups = [];
  context.followup = {status: 'needs_approval', approval: {detail: '审批这次操作'}};
  context.renderComposer(task);
  assert.equal($('approval').hidden, false);
  assert.equal($('approval-detail').textContent, '审批这次操作');
  assert.match($('followup-state').textContent, /上方审批卡/);
  context.Tatai = {approvals: {hasPendingTickets: () => true}};
  context.renderComposer(task);
  assert.equal($('approval').hidden, true);
  assert.match($('followup-state').textContent, /上方审批卡/);

});

test('accepted integrator follow-up removes only its optimistic item and refreshes overview and timeline', async () => {
  const task = {session_id: 'integrator', is_repo_integrator: true, provider: 'claude'};
  const {context, requests} = setup(() => reply({integrator_action: 'troubleshoot', queued: true}, 202), task);
  const item = {sessionId: 'integrator', requestId: 'current', text: '排查推送失败', state: 'pending', model: 'sonnet', effort: 'high'};
  const retained = {requestId: 'different', state: 'failed'};
  const optimistic = [retained, item];
  const refreshed = [];
  Object.assign(context, {busy: false, hookQueuedProvider: () => true, interruptNotice: '', followup: null,
    chosenModel: 'sonnet', chosenEffort: 'high', settingsSignature: 'prior', optimisticItems: () => optimistic,
    renderConversation() {}, showTask() {}, refresh: () => refreshed.push('overview'),
    refreshMessages: () => refreshed.push('timeline'), refreshFollowup: () => assert.fail('normal receipt polling'),
  });
  vm.runInContext(legacy('followups.js'), context);
  await context.sendFollowup(item);
  assert.deepEqual(requests, [{url: '/api/sessions/integrator/followup', method: 'POST', body: {
    input_origin: 'board', prompt: '排查推送失败', client_request_id: 'current', image_ids: [], model: 'sonnet', effort: 'high',
  }}]);
  assert.deepEqual(optimistic, [retained]);
  assert.deepEqual(refreshed, ['overview', 'timeline']);
  assert.equal(context.followup, null);
  assert.equal(context.isFollowupSubmitting('integrator'), false);
});

test('merge cards show summary, scale, and source while keeping branch and commit details folded', () => {
  const {context, jumps} = setupWorktreeCards([
    {session_id: 'source', title: '原会话名', custom_title: '实时会话名'},
  ]);
  const item = {
    event_kind: 'auto_merge', source_session_id: 'source', source_title: '快照会话名',
    target_branch: 'main', branch_name: 'tower/a-long-worktree-branch', merged_commit: 'abcdef012345',
    commits: [{hash: '1234567890ab', subject: '修正进度展示'}], commit_count: 1, file_count: 3,
    files_preview: ['src/timeline.js'], text: '程序自动合回主干',
  };
  const single = context.worktreeIntegrationEventNode(item);
  const header = single.querySelector('.worktree-event-header');
  assert.equal(header.querySelector('.worktree-change-ref').textContent, 'main · abcdef01');
  assert.equal(header.querySelector('.worktree-change-pill').textContent, '自动合回');
  assert.equal(single.querySelector('.worktree-change-summary').textContent, '修正进度展示');
  assert.equal(single.querySelector('.worktree-change-scale').textContent, '1 笔提交 · 3 个文件');
  assert.equal(single.querySelector('.worktree-change-headline').querySelector('.worktree-change-pill'), null);
  assert.equal(single.querySelector('.worktree-change-note'), null);
  const link = single.querySelector('.worktree-source-link');
  assert.equal(link.tagName, 'button');
  assert.equal(link.type, 'button');
  assert.equal(link.textContent, '实时会话名');
  assert.equal(link.title, '实时会话名');
  link.fire('click');
  assert.deepEqual(jumps, ['source']);
  const details = single.querySelector('.worktree-change-details');
  assert.equal(details.tagName, 'details');
  assert.equal(details.open, false);
  assert.equal(details.firstChild.tagName, 'summary');
  assert.equal(details.querySelector('.worktree-change-branches').firstChild.textContent, item.branch_name + ' → main');
  assert.equal(details.querySelector('.worktree-change-commits').firstChild.textContent, '12345678 · 修正进度展示');
  assert.match(details.textContent, /文件预览（共 3 个）.*src\/timeline\.js/);
  assert.ok(single.children.filter(node => node !== details).every(node => !node.textContent.includes(item.branch_name)));

  context.tasks[0].custom_title = '再次改名';
  const multiple = context.worktreeIntegrationEventNode({
    ...item, event_kind: 'manual_merge', change_summary: '完善部署时间线', deploy_requested: true,
    commits: [...item.commits, {hash: 'fedcba98', subject: '补充回归覆盖'}], commit_count: 2,
    text: '从旧版迁移的自定义说明', message: '手动合回主干',
  });
  assert.equal(multiple.querySelector('.worktree-change-summary').textContent, '完善部署时间线');
  assert.equal(multiple.querySelector('.worktree-change-headline').querySelector('.worktree-change-pill').textContent, '共 2 笔提交');
  assert.equal(multiple.querySelector('.worktree-event-header').querySelector('.worktree-change-pill').textContent, '手动合回');
  assert.equal(multiple.querySelector('.worktree-change-meta').querySelector('.worktree-change-pill').textContent, '已请求部署');
  assert.equal(multiple.querySelector('.worktree-source-link').title, '再次改名');
  assert.equal(multiple.querySelector('.worktree-change-note').textContent, '从旧版迁移的自定义说明');
  assert.deepEqual(multiple.querySelector('.worktree-change-commits').children.map(node => node.textContent),
    ['12345678 · 修正进度展示', 'fedcba98 · 补充回归覆盖']);

  context.tasks = [];
  const deleted = context.worktreeIntegrationEventNode(item);
  const label = deleted.querySelector('.worktree-source-label');
  assert.equal(label.tagName, 'span');
  assert.equal(label.title, '快照会话名');
  assert.equal(label.textContent, '快照会话名');
  assert.equal(deleted.querySelector('.worktree-source-link'), null);
});

test('merge cards distinguish an empty merge from history with no change metadata', () => {
  const {context, jumps} = setupWorktreeCards([{session_id: 'live', title: '最新普通会话名'}]);
  const empty = context.worktreeIntegrationEventNode({commit_count: 0, file_count: 0, source_title: '空合回来源'});
  assert.equal(empty.querySelector('.worktree-change-summary').textContent, '无新增代码改动');
  assert.equal(empty.querySelector('.worktree-change-scale').textContent, '无新增文件变动');
  assert.equal(empty.querySelector('.worktree-change-details'), null);
  assert.equal(context.worktreeChangeScaleText(1, null), '1 笔提交');
  assert.equal(context.worktreeChangeScaleText(null, 3), '3 个文件');
  assert.equal(context.worktreeChangeScaleText(null, null), '');

  const history = context.worktreeIntegrationEventNode({source_session_id: 'live', source_title: '早期会话名'});
  assert.equal(history.querySelector('.worktree-change-summary').textContent, '最新普通会话名');
  assert.equal(history.querySelector('.worktree-change-scale'), null);
  assert.equal(history.querySelector('.worktree-change-details'), null);
  const link = history.querySelector('.worktree-source-link');
  assert.equal(link.textContent, '查看来源会话');
  assert.equal(link.title, '最新普通会话名');
  assert.equal(link.attributes['aria-label'], '查看来源会话 最新普通会话名');
  assert.equal(history.textContent.split('最新普通会话名').length, 2);
  link.fire('click');
  assert.deepEqual(jumps, ['live']);
});

test('batch cards group by source in order, deduplicate details and keep explicit and implicit roles distinct', () => {
  const {context, jumps} = setupWorktreeCards([{session_id: 'a', custom_title: '实时 A'}]);
  const shared = {hash: '12345678', subject: '调整卡片'};
  const sourceSessions = [
    {session_id: 'a', title: '历史 A', implicit: true, change_summary: '优化信息层级',
      branch_name: 'tower/a', merged_commit: 'aa1122330000', commit_count: 2, file_count: 2,
      commits: [shared, {hash: 'abcdef01', subject: '改善换行'}], files_preview: ['one.css', 'shared.js']},
    {session_id: 'b', title: '历史 B', implicit: true, change_summary: '优化查询', commit_count: 1, file_count: 1,
      branch_name: 'tower/b', merged_commit: 'bb1122330000'},
    {session_id: 'a', title: '历史 A 第二轮', implicit: false, change_summary: '增加发布分组',
      branch_name: 'tower/a', merged_commit: 'cc1122330000', commit_count: 2, file_count: 2,
      commits: [shared, {hash: 'fabcde98', subject: '显示发布来源'}], files_preview: ['shared.js', 'three.js']},
  ];
  const card = context.worktreeDeployEventNode({batch_id: 'batch-7', batch_seq: 7, event_state: 'completed',
    batch_size: 3, target_branch: 'main', target_commit: '001122334455', source_sessions: sourceSessions,
    text: '部署已通过', post_deploy_commit: {state: 'committed', commit: '776655443322'}});
  assert.equal(card.dataset.batchId, 'batch-7');
  assert.equal(card.dataset.batchSeq, '7');
  assert.ok(matchesClass('worktree-auto-merge-success')(card));
  assert.equal(card.querySelector('.worktree-event-kicker').textContent, '第 7 批已发布（含 3 笔改动）');
  assert.equal(card.querySelector('.worktree-event-header').querySelector('.worktree-change-ref').textContent, '目标分支 main · 00112233');
  assert.match(card.textContent, /部署已通过.*77665544/);
  const sources = card.querySelector('.worktree-batch-sources').children;
  assert.equal(sources.length, 2);
  const [first, second] = sources;
  assert.equal(first.querySelector('.worktree-role-explicit').textContent, '主动发布');
  assert.equal(first.querySelector('.worktree-role-implicit'), null);
  assert.equal(second.querySelector('.worktree-role-implicit').textContent, '顺带合入');
  assert.equal(second.querySelector('.worktree-source-label').textContent, '历史 B');
  assert.deepEqual(first.findAll(matchesClass('worktree-change-summary')).map(node => node.textContent),
    ['优化信息层级', '增加发布分组']);
  assert.match(first.querySelector('.worktree-change-headline').textContent, /共 4 笔提交.*2 次合回/);
  assert.equal(first.querySelector('.worktree-change-scale').textContent, '4 笔提交 · 4 个文件');
  assert.equal(first.querySelector('.worktree-source-link').title, '实时 A');
  first.querySelector('.worktree-source-link').fire('click');
  assert.deepEqual(jumps, ['a']);
  assert.equal(first.querySelector('.worktree-change-ref').textContent, 'aa112233 · cc112233');
  assert.equal(first.querySelector('.worktree-change-details').open, false);
  assert.deepEqual(first.querySelector('.worktree-change-branches').children.map(node => node.textContent), ['tower/a → main']);
  assert.equal(first.querySelector('.worktree-change-commits').children.length, 3);
  assert.deepEqual(first.querySelector('.worktree-change-files').children.map(node => node.textContent),
    ['one.css', 'shared.js', 'three.js']);
  assert.deepEqual(first.querySelector('.worktree-change-merges').children.map(node => node.textContent),
    ['优化信息层级 · aa112233 · tower/a', '增加发布分组 · cc112233 · tower/a']);
});

test('historic batch sources accept title snapshots and strings without assuming a deployment role', () => {
  const {context, jumps} = setupWorktreeCards([{session_id: 'legacy-id', title: '历史来源的当前名称'}]);
  const card = context.worktreeDeployEventNode({batch_seq: 1, event_state: 'running', source_sessions: [
    '未找到的纯字符串会话', {session_id: 'deleted', title: '已删除的快照名称', branch_name: 'tower/old'}, 'legacy-id',
  ]});
  const sources = card.querySelector('.worktree-batch-sources').children;
  assert.deepEqual(sources.map(node => node.querySelector('.worktree-change-summary').textContent),
    ['未找到的纯字符串会话', '已删除的快照名称', '历史来源的当前名称']);
  assert.equal(card.querySelector('.worktree-role-explicit'), null);
  assert.equal(card.querySelector('.worktree-role-implicit'), null);
  assert.equal(card.querySelector('.worktree-change-scale'), null);
  assert.equal(sources[0].querySelector('.worktree-source-link'), null);
  assert.equal(sources[1].querySelector('.worktree-source-link'), null);
  assert.equal(sources[1].querySelector('.worktree-change-details').open, false);
  sources[2].querySelector('.worktree-source-link').fire('click');
  assert.deepEqual(jumps, ['legacy-id']);

  const oldest = context.worktreeDeployEventNode({batch_seq: 2, source_sessions: '单条纯字符串来源'});
  assert.equal(oldest.querySelector('.worktree-event-kicker').textContent, '第 2 批等待部署（含 1 笔改动）');
  assert.equal(oldest.querySelector('.worktree-change-summary').textContent, '单条纯字符串来源');
  assert.equal(oldest.querySelector('.worktree-source-link'), null);
});

test('integration summaries, commit subjects and source titles remain text without inline styling', () => {
  const markup = '<img src=x onerror=alert(1)>';
  const {context} = setupWorktreeCards([{session_id: 'source', custom_title: markup}]);
  const change = {
    title: markup, change_summary: markup,
    commits: [{hash: 'abcdef00', subject: markup}, {hash: 'abcdef11', subject: '回归'}],
  };
  const merge = context.worktreeIntegrationEventNode({...change, source_session_id: 'source'});
  const batch = context.worktreeDeployEventNode({batch_seq: 1, text: markup, source_sessions: [
    {...change, session_id: 'source'}, {...change, session_id: 'deleted'},
  ]});
  for (const card of [merge, batch]) {
    assert.equal(card.querySelector('.worktree-change-summary').textContent, markup);
    assert.equal(card.querySelector('.worktree-change-commits').firstChild.textContent, 'abcdef00 · ' + markup);
    assert.equal(card.querySelector('.worktree-source-link').title, markup);
    assert.equal(card.findAll(node => node.tagName === 'img').length, 0);
    assert.equal(card.findAll(node => Object.hasOwn(node.attributes, 'style')).length, 0);
  }
  assert.equal(merge.querySelector('.worktree-event-kicker').textContent, markup);
  assert.equal(batch.querySelector('.worktree-source-label').textContent, markup);
});


test('peach-cat preserves readable three-layer cards and neutral surfaces in both color schemes', () => {
  const styles = name => readFileSync(path.join(__dirname, '../web/src/styles', name), 'utf8');
  const theme = styles('theme-peach-cat.css');
  const worktree = styles('worktree.css');
  // Extract the media body with balanced braces so assertions cannot match later light rules.
  const darkBody = css => {
    const start = css.indexOf('@media (prefers-color-scheme: dark) {');
    assert.ok(start >= 0);
    let depth = 1;
    const open = css.indexOf('{', start);
    let end = open + 1;
    for (; depth && end < css.length; end++) {
      if (css[end] === '{') depth++;
      if (css[end] === '}') depth--;
    }
    assert.equal(depth, 0);
    return css.slice(open + 1, end - 1);
  };
  const rule = (css, selector) => {
    const start = css.indexOf(selector + ' {');
    assert.ok(start >= 0, 'missing rule: ' + selector);
    return css.slice(css.indexOf('{', start) + 1, css.indexOf('}', start));
  };
  const card = '.worktree-deploy-event:is(.worktree-integration-event, .worktree-batch-event)';
  const overrides = rule(darkBody(theme), 'html[data-theme="peach-cat"] ' + card);
  const variables = css => [...css.matchAll(/(--change-[\w-]+)\s*:/g)].map(match => match[1]).sort();
  assert.deepEqual(variables(overrides), variables(rule(darkBody(worktree), card)),
    'every dark card token must have a pastel-compatible theme override');
  const declarations = css => Object.fromEntries([...css.matchAll(/([\w-]+)\s*:\s*([^;]+);/g)]
    .map(match => [match[1], match[2].trim()]));
  const tokens = declarations(rule(theme, 'html[data-theme="peach-cat"]'));
  const resolve = value => value.startsWith('var(') ? resolve(tokens[value.slice(4, -1)]) : value;
  const luminance = color => {
    const rgb = color.slice(1).match(/../g).map(hex => parseInt(hex, 16) / 255)
      .map(v => v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
    return rgb.reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
  };
  const contrast = (a, b) => {
    const values = [a, b].map(value => luminance(resolve(value))).sort((x, y) => y - x);
    return (values[0] + 0.05) / (values[1] + 0.05);
  };
  const foregrounds = declarations(overrides);
  for (const surface of ['--peach-surface', '--peach-mac-mint', '--peach-mac-lemon']) {
    for (const ink of ['--change-ink', '--change-muted', '--change-link']) {
      assert.ok(contrast(foregrounds[ink], tokens[surface]) >= 4.5, ink + ' on ' + surface);
    }
    assert.ok(contrast(foregrounds['--change-focus'], tokens[surface]) >= 3);
  }
  assert.ok(contrast(foregrounds['--change-explicit-ink'], foregrounds['--change-explicit-bg']) >= 4.5);
  const neutral = 'html[data-theme="peach-cat"] :is(.worktree-batch-event, .worktree-integration-event).worktree-lifecycle-neutral';
  for (const css of [theme.slice(0, theme.indexOf('@media (prefers-color-scheme: dark)')), darkBody(theme)]) {
    assert.deepEqual(declarations(rule(css, neutral)), {
      background: 'var(--peach-surface)', 'border-color': 'var(--border-default)', color: 'var(--peach-ink-soft)',
    });
  }
  // Peach-cat's recovery overrides live outside the media query and apply in either scheme.
  const sharedTheme = theme.slice(theme.indexOf('@media (prefers-color-scheme: dark)') + darkBody(theme).length + 2);
  for (const selector of ['.worktree-error-pre', '.worktree-integrator-notice:not(.worktree-lifecycle-neutral)',
    '.worktree-integration-actions .worktree-action-primary:not(:disabled)']) {
    for (const colors of [declarations(rule(worktree, selector)), declarations(rule(darkBody(worktree), selector)),
      declarations(rule(sharedTheme, 'html[data-theme="peach-cat"] ' + selector))]) {
      assert.ok(contrast(colors.color, colors.background) >= 4.5, selector);
    }
  }
});

test('merged badge shows merge timestamp and updates when a newer merge completes', () => {
  const firstAt = Math.floor(Date.now() / 1000) - 600;
  const secondAt = Math.floor(Date.now() / 1000) - 60;
  const task = {
    session_id: 'merged-time',
    worktree: {
      managed_by_tower: true,
      status: 'merged',
      meta: {merged_target: 'p/xuefanggang/reader-report', merged_at: firstAt},
      auto_merge: {state: 'merged', target_branch: 'p/xuefanggang/reader-report', at: firstAt},
    },
  };
  const {context, detail} = setup(() => reply({ok: true}), task);
  context.renderWorktreeDetail(task);
  const firstBadge = detail.findAll(matchesClass('worktree-auto-merge-success'))[0];
  assert.match(firstBadge.textContent, /^已合回 p\/xuefanggang\/reader-report · (?:今天 |\d{2}-\d{2} )\d{2}:\d{2}$/);
  assert.match(firstBadge.title || '', /^合回时间：/);

  const firstText = firstBadge.textContent;
  task.worktree.meta.merged_at = secondAt;
  task.worktree.auto_merge.at = secondAt;
  context.renderWorktreeDetail(task);
  const secondBadge = detail.findAll(matchesClass('worktree-auto-merge-success'))[0];
  assert.match(secondBadge.textContent, /^已合回 p\/xuefanggang\/reader-report · (?:今天 |\d{2}-\d{2} )\d{2}:\d{2}$/);
  assert.notEqual(secondBadge.textContent, firstText);
});

test('integrator callback controls remain available during deployment and use batch-specific requests', async () => {
  let release;
  const handoff = {integrator_session_id: 'integrator', batch_id: 'batch-7', batch_seq: 7, state: 'started'};
  const callback = {batch_id: 'batch-7', batch_seq: 7, batch_state: 'started', mode: 'continue'};
  const task = {session_id: 'origin', status: 'completed', worktree: {
    managed_by_tower: true, status: 'merged', deploy_running: true, deploy_handoff: handoff,
  }};
  const {context, detail, requests} = setup(({method}) => method === 'POST'
    ? new Promise(resolve => { release = resolve; }) : reply({ok: true}), task);
  const button = label => detail.findAll(withText('button', label))[0];
  const render = (state, flags = {}) => {
    task.worktree.deploy_callback = {...callback, state, ...flags};
    context.renderWorktreeDetail(task);
  };
  const act = async (label, action, next) => {
    assert.equal(button(label).disabled, false);
    const pending = button(label).fire('click');
    assert.equal(button(label).disabled, true);
    assert.deepEqual(requests.filter(request => request.method === 'POST').at(-1), {
      url: '/api/sessions/origin/worktree/deploy-callback', method: 'POST',
      body: {action, batch_id: 'batch-7', batch_seq: 7},
    });
    const updated = {...callback, ...next};
    release(reply({ok: true, worktree: {...task.worktree, deploy_callback: updated}, deploy_callback: updated}));
    await pending;
    assert.equal(task.deploy_callback.state, next.state);
  };

  render('armed', {can_cancel: true});
  assert.match(detail.textContent, /完成后将自动唤醒继续/);
  await act('取消自动回调', 'cancel', {state: 'canceled', can_restore: true});
  assert.match(detail.textContent, /已取消自动回调（完成后仅通知）/);
  await act('恢复自动回调', 'restore', {state: 'armed', can_cancel: true});
  render('armed', {mode: 'report'});
  assert.match(detail.textContent, /完成后将自动汇报验收结果/);
  render('dispatching');
  assert.match(detail.textContent, /正在唤醒会话投递回执/);
  render('pending', {can_cancel: true});
  assert.match(detail.textContent, /当前回合结束后将自动回调/);
  assert.equal(button('取消自动回调').disabled, false);

  task.worktree.deploy_running = false;
  handoff.state = callback.batch_state = 'blocked';
  render('superseded');
  assert.match(detail.textContent, /已由更新部署批次接替 · 阻塞后续集成/);
  handoff.state = callback.batch_state = 'settled';
  render('canceled');
  assert.match(detail.textContent, /已取消自动回调（未唤醒会话）/);
  render('failed', {can_replay: true});
  assert.match(detail.textContent, /自动回调派发失败/);
  await act('补发回执给会话', 'replay', {state: 'pending'});
});

test('the worktree shows the deployment rejection even when a no-changes job has the same message', () => {
  const message = '主干最新提交已成功部署';
  const task = {session_id: 'origin', status: 'completed', worktree: {
    managed_by_tower: true, status: 'active',
    deploy_handoff_warning: {reason: 'already_deployed', message, at: 2, turn_at: 1, continue_requested: true},
    latest_integration_job: {job_id: 'job', state: 'skipped', merged_commit: 'abc123', message,
      meta: {reason: 'no_changes'}},
  }};
  const {context, detail} = setup(() => reply({ok: true}), task);
  context.renderWorktreeDetail(task);
  const notices = detail.findAll(withText('div', message));
  assert.equal(notices.length, 1);
  assert.equal(notices[0].attributes.role, 'alert');
  task.worktree.deploy_handoff_warning.message = '本轮未开启自动部署';
  context.renderWorktreeDetail(task);
  assert.doesNotMatch(detail.textContent, /主干最新提交已成功部署/);
  assert.match(detail.textContent, /本轮未开启自动部署/);
  task.worktree.deploy_handoff_warning = {};
  context.renderWorktreeDetail(task);
  assert.doesNotMatch(detail.textContent, /本轮未开启自动部署/);
  assert.equal(detail.findAll(matchesClass('worktree-alert')).length, 0);
});

test('the worktree displays a rejection only once when the skipped task already shows the message', () => {
  const message = '用户已要求暂不部署';
  const task = {session_id: 'origin', status: 'completed', worktree: {
    managed_by_tower: true, status: 'active',
    deploy_handoff_warning: {reason: 'deploy_declined', message, at: 2, turn_at: 1, continue_requested: true},
    latest_integration_job: {job_id: 'job', state: 'skipped', message, meta: {blocker: 'user_skipped'}},
  }};
  const {context, detail} = setup(() => reply({ok: true}), task);
  context.renderWorktreeDetail(task);
  assert.equal(detail.findAll(withText('div', message)).length, 1);
});

test('pre-merge callback omits batch identifiers and an older blocked batch still surfaces its notice', async () => {
  const callback = {batch_id: null, batch_seq: null, batch_state: 'merging', state: 'armed', can_cancel: true};
  const task = {session_id: 'deferred', status: 'completed', worktree: {
    managed_by_tower: true, status: 'active', auto_merge: {state: 'merging'},
    deferred_deploy: {requested: true, at: 2}, deploy_callback: callback,
    deploy_terminal_notice: {batch_id: 'old-batch', batch_seq: 6, batch_state: 'blocked', summary: '旧批次验收受阻'},
  }};
  const {context, detail, requests} = setup(({method}) => {
    if (method !== 'POST') return reply({ok: true});
    const canceled = {...callback, state: 'canceled', can_cancel: false, can_restore: true};
    return reply({ok: true, worktree: {...task.worktree, deploy_callback: canceled}, deploy_callback: canceled});
  }, task);
  context.renderWorktreeDetail(task);
  assert.match(detail.textContent, /已登记主分支部署.*完成后将自动汇报验收结果/);
  assert.match(detail.textContent, /第 6 批主干部署受阻 · 阻塞后续集成 · 旧批次验收受阻/);
  await detail.findAll(withText('button', '取消自动回调'))[0].fire('click');
  assert.deepEqual(requests.find(request => request.method === 'POST').body, {action: 'cancel'});
  assert.equal(detail.findAll(withText('button', '恢复自动回调'))[0].disabled, false);
});

test('orchestration_delivery_blocker surfaces as a visible alert and clears when released', () => {
  const blocker = '存在未解决的 P0/P1 审查告警';
  const task = {session_id: 'gated', status: 'completed', worktree: {
    managed_by_tower: true, status: 'active',
    orchestration_delivery_blocker: blocker,
  }};
  const {context, detail} = setup(() => reply({ok: true}), task);
  context.renderWorktreeDetail(task);
  const alerts = detail.findAll(matchesClass('worktree-alert'));
  assert.equal(alerts.length, 1);
  assert.equal(alerts[0].attributes.role, 'alert');
  assert.match(alerts[0].textContent, /自动合回\/部署等待放行：存在未解决的 P0\/P1 审查告警/);
  task.worktree.orchestration_delivery_blocker = null;
  context.renderWorktreeDetail(task);
  assert.equal(detail.findAll(matchesClass('worktree-alert')).length, 0);
});

test('terminal no-action deploy_callback is hidden and active merged worktree omits default low-signal hints', () => {
  const task = {session_id: 'clean-wt', status: 'completed', worktree: {
    managed_by_tower: true,
    branch_name: 'tower/clean-branch',
    base_ref: 'tatai-v1',
    status: 'active',
    size_bytes: 50 * 1024 * 1024,
    auto_merge: {state: 'merged', target_branch: 'tatai-v1'},
    deploy_callback: {batch_id: 'batch-19', batch_seq: 19, state: 'dispatched'},
  }};
  const {context, detail} = setup(() => reply({
    ok: true,
    status_detail: {status: 'active', disk_bytes: 50 * 1024 * 1024, disk_bytes_estimated: true, has_uncommitted: false},
  }), task);
  context.renderWorktreeDetail(task);

  assert.equal(detail.findAll(matchesClass('worktree-alert')).length, 0);
  assert.doesNotMatch(detail.textContent, /已向会话投递回调/);
  assert.doesNotMatch(detail.textContent, /看板托管|估算占用|可用/);
  assert.equal(detail.findAll(matchesClass('worktree-hint')).length, 0);
  const summary = detail.findAll(matchesClass('worktree-summary'))[0];
  assert.match(summary.title, /看板托管.*基线 tatai-v1.*50 MiB.*可用/);
  const branchBadge = detail.findAll(matchesClass('worktree-badge-branch'))[0];
  assert.equal(branchBadge.title, 'tower/clean-branch · 看板托管');

  for (const terminalState of ['reported', 'dismissed']) {
    task.worktree.deploy_callback = {batch_id: 'batch-19', batch_seq: 19, state: terminalState};
    context.renderWorktreeDetail(task);
    assert.equal(detail.findAll(matchesClass('worktree-alert')).length, 0, terminalState);
  }
  task.worktree.deploy_callback = {batch_id: 'batch-19', batch_seq: 19, state: 'dispatched', can_replay: true};
  context.renderWorktreeDetail(task);
  assert.equal(detail.findAll(matchesClass('worktree-alert')).length, 1);
  assert.match(detail.textContent, /补发回执给会话/);

  task.worktree.deploy_callback = null;
  task.worktree.auto_merge = null;
  context.renderWorktreeDetail(task);
  const unmergedHint = detail.findAll(matchesClass('worktree-hint'))[0];
  assert.ok(unmergedHint);
  assert.equal(unmergedHint.textContent, '基线 tatai-v1');
});
