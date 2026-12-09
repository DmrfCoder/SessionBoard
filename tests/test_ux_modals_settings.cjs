'use strict';

const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');

class Element {
  constructor(doc, tag) {
    this.doc = doc;
    this.tagName = tag;
    this.children = [];
    this.dataset = {};
    this.attrs = {};
    this.listeners = new Map();
    this.disabled = false;
    this.className = '';
    this.classList = {
      add: name => { this.className += ' ' + name; },
      remove: name => { this.className = this.className.split(' ').filter(value => value !== name).join(' '); },
      contains: name => this.className.split(' ').includes(name),
    };
  }
  get childNodes() { return this.children; }
  get firstChild() { return this.children[0] || null; }
  get options() { return this.children; }
  get isConnected() { return this.doc.body.contains(this); }
  get textContent() { return (this.text || '') + this.children.map(node => node.textContent).join(''); }
  set textContent(value) { this.replaceChildren(); this.text = String(value); }
  contains(node) { return this === node || this.children.some(child => child.contains(node)); }
  append(...nodes) {
    for (const node of nodes) {
      if (node == null) continue;
      node.remove();
      node.parentElement = this;
      this.children.push(node);
    }
  }
  add(node) { this.append(node); }
  removeChild(node) {
    this.children = this.children.filter(child => child !== node);
    node.parentElement = null;
  }
  replaceChildren(...nodes) {
    for (const child of this.children) child.parentElement = null;
    this.children = [];
    this.text = '';
    this.append(...nodes);
  }
  remove() { this.parentElement?.removeChild(this); }
  setAttribute(name, value) {
    assert.notEqual(name, 'style');
    this.attrs[name] = String(value);
  }
  removeAttribute(name) { delete this.attrs[name]; }
  addEventListener(name, listener, options) { this.listeners.set(name, {listener, options}); }
  dispatch(name, props = {}) {
    const entry = this.listeners.get(name);
    if (entry?.options?.once) this.listeners.delete(name);
    return entry?.listener({target: this, currentTarget: this, preventDefault() {}, ...props});
  }
  click() { return this.dispatch('click'); }
  focus() { this.doc.activeElement = this; }
  showModal() { assert.equal(this.open, undefined); this.open = true; }
  close() { this.open = false; this.dispatch('close'); }
  find(predicate) {
    return predicate(this) ? this : this.children.map(node => node.find(predicate)).find(Boolean);
  }
  findAll(predicate) {
    return [...(predicate(this) ? [this] : []), ...this.children.flatMap(node => node.findAll(predicate))];
  }
  querySelector(selector) {
    if (selector.startsWith('.')) return this.find(byClass(selector.slice(1)));
    return null;
  }
  querySelectorAll(selector) {
    if (selector === '.team-checkpoint-actions button') {
      return this.find(byClass('team-checkpoint-actions'))?.findAll(node => node.tagName === 'button') || [];
    }
    return [];
  }
}

function makeDocument() {
  const doc = {
    createElement(tag) { return new Element(doc, tag); },
    createTextNode(text) { const node = new Element(doc, '#text'); node.textContent = text; return node; },
    getElementById(id) { return doc.body.find(node => node.id === id); },
    querySelector(selector) { return doc.body.querySelector(selector); },
    addEventListener() {},
    removeEventListener() {},
  };
  doc.body = doc.createElement('body');
  return doc;
}

function makeClock() {
  let key = 0;
  const jobs = new Map();
  return {
    jobs,
    setTimeout(fn, delay) {
      jobs.set(++key, {fn, delay});
      return key;
    },
    clearTimeout(id) { jobs.delete(id); },
    run(delay) {
      for (const [id, job] of jobs) {
        if (job.delay !== delay) continue;
        jobs.delete(id);
        job.fn();
      }
    },
  };
}

const deferred = () => {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return {promise, resolve};
};
const reply = (data, status = 200) => ({ok: status < 400, status, text: async () => JSON.stringify(data)});
const byClass = name => node => node.classList.contains(name);
const byData = (key, value) => node => node.dataset[key] === value;
const byText = text => node => node.tagName === 'button' && node.textContent === text;
const turn = () => new Promise(resolve => setImmediate(resolve));
const source = name => readFileSync(path.join(__dirname, '../web/src', name), 'utf8');

function legacy(names, extra = {}) {
  const document = makeDocument();
  const clock = makeClock();
  const context = vm.createContext({
    AbortController,
    document,
    $: id => document.getElementById(id),
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    Option: function Option(text, value) {
      const node = document.createElement('option');
      node.textContent = text;
      node.value = value;
      return node;
    },
    readJson: async response => JSON.parse(await response.text()),
    ...extra,
  });
  vm.runInContext(names.map(name => source('legacy/' + name)).join('\n'), context);
  return {context, document, clock};
}

test('Toast is CSP-safe, deduplicates, caps visible notices, expires and disposes', () => {
  const document = makeDocument();
  const clock = makeClock();
  const context = vm.createContext({document, setTimeout: clock.setTimeout, clearTimeout: clock.clearTimeout});
  const code = source('toast.js');
  assert.doesNotMatch(code, /style\s*=|\.style\b|innerHTML/);
  vm.runInContext(code.replace('export function', 'function'), context);
  const toast = context.createToast({document});
  toast.info('<b>原始文字</b>');
  toast.info('<b>原始文字</b>');
  const stack = document.body.find(byClass('tatai-toast-stack'));
  assert.equal(stack.attrs.role, 'status');
  assert.equal(stack.attrs['aria-live'], 'polite');
  assert.equal(stack.children.length, 1);
  assert.equal(stack.children[0].textContent, '<b>原始文字</b>');
  toast.success('保存成功');
  toast.error('保存失败');
  toast.show('切换成功', 'ok');
  assert.equal(stack.children.length, 3);
  assert.equal(stack.children[2].classList.contains('is-success'), true);
  clock.run(5000);
  assert.equal(stack.children.length, 0);
  toast.info('即将关闭');
  toast.dispose();
  assert.equal(document.body.children.length, 0);
  assert.equal(clock.jobs.size, 0);
});

test('requestJson bounds relay/local requests and body reads and propagates AbortSignal', async () => {
  const clock = makeClock();
  const context = vm.createContext({
    AbortController, DOMException, setTimeout: clock.setTimeout, clearTimeout: clock.clearTimeout,
  });
  vm.runInContext(source('settings/api.js').replaceAll('export ', ''), context);
  let effectiveSignal;
  const net = {
    request(_url, {signal}) {
      effectiveSignal = signal;
      return reply({}).text().then(() => ({ok: true, status: 200, text: () => deferred().promise}));
    },
  };
  const local = context.requestJson(net, '/settings');
  await Promise.resolve();
  clock.run(12000);
  await assert.rejects(local, /请求超时/);
  assert.equal(effectiveSignal.aborted, true);

  net.transport = {name: 'relay'};
  const relay = context.requestJson(net, '/settings');
  assert.equal([...clock.jobs.values()][0].delay, 20000);
  clock.run(20000);
  await assert.rejects(relay, /请求超时/);

  const outside = new AbortController();
  const aborted = context.requestJson(net, '/settings', {signal: outside.signal, timeoutMs: 50});
  assert.equal([...clock.jobs.values()][0].delay, 50);
  outside.abort();
  await assert.rejects(aborted, {name: 'AbortError'});
  assert.equal(effectiveSignal.aborted, true);
  assert.equal(clock.jobs.size, 0);
});

test('settings abort old tabs and host reprobes when results arrive out of order', async () => {
  const {createSettings} = await import('../web/src/settings/index.js');
  const document = makeDocument();
  const probes = [], healthChanges = [];
  const pendingPrefs = deferred();
  let prefsSignal;
  const settings = createSettings({
    document,
    onHealthChanged: health => healthChanges.push(health),
    net: {
      request(url, {signal}) {
        if (url === '/api/admin/app-prefs') {
          prefsSignal = signal;
          return pendingPrefs.promise;
        }
        if (url.startsWith('/api/admin/health?')) {
          const response = deferred();
          probes.push({signal, response});
          return response.promise;
        }
        return reply({});
      },
    },
  });
  const opening = settings.open('hosts');
  assert.ok(document.body.find(byClass('cn-skeleton')));
  const reprobe = document.body.find(byData('action', 'reprobe-hosts')).dispatch('click');
  assert.equal(probes[0].signal.aborted, true);
  probes[1].response.resolve(reply({overall_status: 'ok'}));
  await reprobe;
  probes[0].response.resolve(reply({overall_status: 'error'}));
  await opening;
  assert.deepEqual(healthChanges, [{overall_status: 'ok'}]);
  const about = settings.switchTab('about');
  settings.close();
  assert.equal(prefsSignal.aborted, true);
  pendingPrefs.resolve(reply({}));
  await about;
});

test('health only publishes the newest probe and aborts when closed', async () => {
  const {createHealth} = await import('../web/src/health/index.js');
  const document = makeDocument(), probes = [], summaries = [];
  const health = createHealth({
    document,
    onSummaryChange: summary => summaries.push(summary.overall_status),
    net: {request(_url, {signal}) {
      const response = deferred();
      probes.push({signal, response});
      return response.promise;
    }},
  });
  const first = health.open();
  const second = health.load({refresh: true});
  assert.equal(probes[0].signal.aborted, true);
  probes[1].response.resolve(reply({overall_status: 'ok'}));
  await second;
  probes[0].response.resolve(reply({overall_status: 'error'}));
  await first;
  assert.deepEqual(summaries, ['ok']);
  const third = health.load();
  health.close();
  assert.equal(probes[2].signal.aborted, true);
  await third;
  assert.deepEqual(summaries, ['ok']);
});

test('login setting keeps optimistic checkbox, rolls back failures and ignores stale reads after success', async () => {
  const {createAboutTab} = await import('../web/src/settings/about-tab.js');
  const doc = makeDocument();
  const saves = [], notices = [];
  const tab = createAboutTab({doc, onNotify: (...args) => notices.push(args), net: {
    request(url, init) {
      if (init.method === 'PUT') {
        const response = deferred();
        saves.push(response);
        return response.promise;
      }
      return reply(url === '/api/admin/app-prefs' ? {auto_open_at_login: true} : {runtime: {}});
    },
  }});
  const checkbox = () => doc.body.find(byData('field', 'auto-open-at-login'));
  await tab.mount(doc.body);
  checkbox().checked = false;
  let saving = checkbox().dispatch('change');
  assert.equal(checkbox().checked, false);
  assert.equal(checkbox().disabled, true);
  assert.match(doc.body.textContent, /保存中/);
  saves[0].resolve(reply({error: '写入失败'}, 500));
  await saving;
  assert.equal(checkbox().checked, true);
  assert.deepEqual(notices.at(-1), ['写入失败', 'error']);
  checkbox().checked = false;
  saving = checkbox().dispatch('change');
  saves[1].resolve(reply({app_prefs: {auto_open_at_login: false}}));
  await saving;
  await tab.refresh();
  assert.equal(checkbox().checked, false);
  assert.equal(checkbox().disabled, false);
});

test('host switches select the requested value before response and roll back with a notification', async () => {
  const {createHostsTab} = await import('../web/src/settings/hosts-tab.js');
  const doc = makeDocument(), saves = [], notices = [];
  const tab = createHostsTab({doc, isRelay: true, onNotify: (...args) => notices.push(args), net: {
    request(url, {method}) {
      if (method === 'POST') {
        const response = deferred();
        saves.push(response);
        return response.promise;
      }
      return reply(url === '/api/worktrees' ? {settings: {auto_merge_on_complete: true}} : {mode: 'app'});
    },
  }});
  await tab.mount(doc.body);
  const mode = value => doc.body.find(byData('agyMode', value));
  const switching = mode('cli').click();
  assert.equal(mode('cli').attrs['aria-pressed'], 'true');
  assert.ok(mode('cli').classList.contains('is-action-busy'));
  await tab.refresh();
  assert.equal(mode('cli').attrs['aria-pressed'], 'true');
  saves[0].resolve(reply({error: '切换失败'}, 409));
  await switching;
  assert.equal(mode('app').attrs['aria-pressed'], 'true');
  assert.deepEqual(notices.at(-1), ['切换失败', 'error']);

  const worktreeCard = () => doc.body.find(byData('section', 'worktree-auto-merge'));
  const disabling = worktreeCard().find(byText('关闭')).click();
  assert.match(worktreeCard().textContent, /默认关闭.*保存中/);
  saves[1].resolve(reply({error: 'remote_cap'}, 403));
  await disabling;
  assert.match(worktreeCard().textContent, /默认开启/);
  assert.deepEqual(notices.at(-1), ['当前设备无权修改全局 Worktree 设置，请在主机端修改或授权。', 'error']);
});

test('storage confirmation preserves the input node and focus while updating its button', async () => {
  const {createStorageTab} = await import('../web/src/settings/storage-tab.js');
  const doc = makeDocument();
  const response = deferred();
  const tab = createStorageTab({
    doc,
    net: {request: url => url.endsWith('/prune') ? response.promise : reply({directories: {}})},
  });
  await tab.mount(doc.body);
  const input = doc.body.find(byData('field', 'clear-confirm-input'));
  const clear = doc.body.find(byData('action', 'storage-clear-all'));
  input.focus();
  for (const value of ['C', 'CL', 'CLE', 'CLEA', 'CLEAR']) {
    input.value = value;
    input.dispatch('input');
    assert.equal(doc.body.find(byData('field', 'clear-confirm-input')), input);
    assert.equal(doc.activeElement, input);
    assert.equal(clear.disabled, value !== 'CLEAR');
  }
  const pruning = doc.body.find(byData('action', 'storage-prune-preview')).click();
  assert.ok(doc.body.find(byText('正在预览…')).classList.contains('is-action-busy'));
  response.resolve(reply({prune: {removed_files: 2}}));
  await pruning;
  assert.match(doc.body.textContent, /可清理 2 个/);
});

test('team modal is mounted before the catalog returns and an open modal is reused on double click', async () => {
  const catalog = deferred();
  const {context, document} = legacy(['teams.js'], {
    providerName: host => host,
    tasks: [{session_id: 's', provider: 'codex'}],
    fetch: () => catalog.promise,
  });
  const opening = context.openSessionTeamModal('s');
  const modal = document.body.find(byClass('team-modal-backdrop'));
  assert.ok(modal);
  assert.equal(document.body.children.length, 1);
  assert.match(modal.textContent, /开启多 Agent 协作/);
  const again = context.openSessionTeamModal('s');
  catalog.resolve(reply({presets: [], roles: []}));
  await Promise.all([opening, again]);
  assert.equal(document.body.find(byClass('team-modal-backdrop')), modal);
});

test('team checkpoint and retry reject duplicate actions, apply an overlay and preserve server snapshots', async () => {
  const requests = [], notices = [];
  const checkpoint = {kind: 'stage_confirm', checkpoint_id: 'check-1'};
  const task = {session_id: 's', status: 'failed', team: {enabled: true, status: 'paused_checkpoint', checkpoint}};
  const {context, document} = legacy(['teams.js'], {
    tasks: [task],
    selected: 's',
    selectionGeneration: 10,
    currentComputerEpoch: () => 'desktop-A',
    Tatai: {toast: {show: (...args) => notices.push(args)}},
    fetch(_url, init) {
      const response = deferred();
      requests.push({response, body: JSON.parse(init.body)});
      return response.promise;
    },
  });
  const card = document.createElement('section'), button = document.createElement('button');
  card.append(button);
  button.textContent = '继续';
  const first = context.continueTeamCheckpoint('s', '', '', {btn: button, card});
  await context.continueTeamCheckpoint('s', '', '', {btn: button, card});
  assert.equal(requests.length, 1);
  assert.equal(requests[0].body.checkpoint_id, 'check-1');
  assert.equal(Object.hasOwn(requests[0].body, 'bypass_stage_budget'), false);
  assert.equal(button.disabled, true);
  assert.equal(button.textContent, '继续执行中…');
  assert.equal(context.tasks[0].team.status, 'running');
  const fresh = {...task, title: '服务器刚更新的名称'};
  assert.equal(context.applyPendingTeamGateRulings([fresh], 'desktop-B')[0], fresh);
  context.tasks = context.applyPendingTeamGateRulings([fresh], 'desktop-A');
  assert.equal(context.teamGateSnapshotTasks(context.tasks)[0], fresh);
  requests[0].response.resolve(reply({error: '连接不可用'}, 409));
  await first;
  assert.equal(context.tasks[0], fresh);
  assert.equal(button.disabled, false);
  assert.deepEqual(notices.at(-1), ['连接不可用', 'error']);

  const failed = {...task, team: {enabled: true, status: 'failed'}};
  context.tasks = [failed];
  const retry = context.retryTeamSession('s', button);
  await context.retryTeamSession('s', button);
  assert.equal(requests.length, 2);
  assert.equal(button.textContent, '重试中…');
  assert.equal(context.tasks[0].team.status, 'running');
  requests[1].response.resolve(reply({team: {enabled: true, status: 'running'}}));
  await retry;
  assert.equal(context.applyPendingTeamGateRulings([failed], 'desktop-A')[0].team.status, 'running');
  assert.equal(context.applyPendingTeamGateRulings([failed], 'desktop-B')[0].team.status, 'failed');
});

test('Worktree launch promotes a queued preflight immediately and reuses fresh same-project results', async () => {
  const requests = [];
  const preflight = {is_git_repo: true, current_branch: 'main', default_enable_worktree: true};
  const {context, document, clock} = legacy(['worktree.js'], {
    requestWorktreeJson(_path, body) { requests.push(body); return Promise.resolve(preflight); },
  });
  const container = document.createElement('div');
  const choice = context.updateWorktreeChoice(container, null, {cwd: '/repo', host: 'codex'});
  assert.equal(requests.length, 0);
  assert.ok([...clock.jobs.values()].some(job => job.delay === 220));
  const launch = context.worktreeLaunchChoice(choice);
  assert.equal(requests.length, 1);
  assert.match(container.textContent, /预检仓库中/);
  assert.equal((await launch).worktree_mode, 'worktree');
  assert.equal(clock.jobs.size, 0);

  const reused = context.updateWorktreeChoice(container, null, {cwd: '/repo', host: 'codex'});
  assert.equal((await context.worktreeLaunchChoice(reused)).worktree_mode, 'worktree');
  assert.equal(requests.length, 1);
  reused.preflightAt -= 16000;
  const expired = context.worktreeLaunchChoice(reused);
  assert.equal(requests.length, 2);
  await expired;
  const otherHost = context.updateWorktreeChoice(container, null, {cwd: '/repo', host: 'claude'});
  await context.worktreeLaunchChoice(otherHost);
  assert.equal(requests.length, 3);
});

test('Worktree cleanup keeps its dialog busy through precheck and explicitly reconfirms a 409', async () => {
  const requests = [];
  const task = {session_id: 's', worktree: {status: 'cleaned', branch_name: 'topic'}};
  const {context, document} = legacy(['api.js', 'worktree.js'], {
    tasks: [task],
    selected: 's',
    renderList() {},
    refresh: async () => {},
    fetch(url, init) {
      const response = deferred();
      requests.push({url, response, body: JSON.parse(init.body)});
      return response.promise;
    },
  });
  const create = (tag, id) => {
    const node = document.createElement(tag);
    node.id = id;
    return node;
  };
  const detail = create('div', 'worktree-detail');
  const dialog = create('dialog', 'worktree-action-modal');
  const title = create('h2', 'worktree-action-title');
  const body = create('div', 'worktree-action-body');
  const close = create('button', 'close');
  dialog.querySelector = () => close;
  dialog.append(title, body, close);
  document.body.append(detail, dialog);
  context.renderWorktreeDetail(task);
  const state = vm.runInContext('worktreeDetailState', context);
  const removing = context.runWorktreeAction(state, () => context.removeSessionWorktree(state));
  const confirm = body.find(byText('确认清理'));
  body.find(node => node.tagName === 'input').checked = false;
  const initial = confirm.click();
  assert.equal(dialog.open, true);
  assert.equal(close.disabled, true);
  assert.equal(confirm.textContent, '清理中…');
  assert.match(detail.textContent, /正在清理隔离目录/);
  assert.deepEqual(requests[0].body, {force: false, delete_branch: false});

  requests[0].response.resolve(reply({requires_force: true, uncommitted_files: ['draft.txt']}, 409));
  await initial;
  assert.equal(dialog.open, true);
  assert.equal(close.disabled, false);
  assert.match(title.textContent, /强制清理/);
  assert.match(body.textContent, /draft.txt/);
  const forced = body.find(byText('确认强制清理')).click();
  assert.deepEqual(requests[1].body, {force: true, delete_branch: false});
  requests[1].response.resolve(reply({ok: true}));
  await forced;
  await removing;
  assert.equal(dialog.open, false);
  assert.match(detail.textContent, /已清理隔离目录/);
});

test('share creation presents a copyable link before refresh and revoke rolls back in place', async () => {
  const reads = [], mutations = [], notices = [];
  const share = {share_id: 'one', url: 'https://board.test/share#key', label: '协作链接', mode: 'view'};
  const {context, document} = legacy(['shares.js'], {
    tasks: [{session_id: 's', provider: 'codex'}],
    Tatai: {toast: {show: (...args) => notices.push(args)}},
    copyText: async () => true,
    fetchBoardJson() {
      const response = deferred();
      reads.push(response);
      return response.promise;
    },
    fetch(_path, _init) {
      const response = deferred();
      mutations.push(response);
      return response.promise;
    },
  });
  const opening = context.openSessionShareModal('s');
  reads[0].resolve({shares: []});
  await opening;
  const creating = document.body.find(byText('生成分享链接')).click();
  assert.ok(document.body.find(byText('正在生成…')));
  mutations[0].resolve(reply({share}));
  await creating;
  assert.equal(reads.length, 2);
  assert.ok(document.body.find(byClass('share-created-box')));
  assert.ok(document.body.find(byClass('share-item')));
  reads[1].resolve({shares: []});
  await turn();
  assert.ok(document.body.find(byClass('share-item')));

  const revoking = document.body.find(byText('撤销')).click();
  assert.equal(document.body.find(byClass('share-item')), undefined);
  assert.equal(document.body.find(byClass('share-created-box')), undefined);
  mutations[1].resolve(reply({error: '撤销请求失败'}, 500));
  await revoking;
  assert.deepEqual(notices.at(-1), ['撤销请求失败', 'error']);
  assert.ok(document.body.find(byClass('share-item')));
  assert.ok(document.body.find(byClass('share-created-box')));
  reads[2].resolve({shares: [share]});
  await turn();
  const confirmed = document.body.find(byText('撤销')).click();
  mutations[2].resolve(reply({ok: true}));
  await confirmed;
  reads[3].resolve({shares: [share]});
  await turn();
  assert.equal(document.body.find(byClass('share-item')), undefined);
});

test('file preview Back reuses the cached parent and download failure restores the trigger', async () => {
  const requests = [], notices = [];
  const {context, document} = legacy(['file-preview.js'], {
    URL: {createObjectURL: () => 'blob:preview', revokeObjectURL() {}},
    Tatai: {
      toast: {show: (...args) => notices.push(args)},
      net: {request(url) {
        const response = deferred();
        requests.push({url, response});
        return response.promise;
      }},
    },
  });
  const parent = {name: 'parent', kind: 'directory'};
  vm.runInContext('filePreviewOpen=true; previewAbort=new AbortController()', context);
  context.sample = parent;
  vm.runInContext("previewStack.push({ref:'/parent',sessionId:'s',data:sample})", context);
  let rendered;
  context.renderFilePreview = (data, id) => { rendered = [data, id]; };
  assert.equal(context.filePreviewBack(), parent);
  assert.deepEqual(rendered, [parent, 's']);
  assert.equal(requests.length, 0);

  const button = document.createElement('button');
  button.textContent = '下载文件';
  const downloading = context.triggerPreviewDownload('/download', 'a.txt', button);
  const duplicate = context.triggerPreviewDownload('/download', 'a.txt', button);
  await duplicate;
  assert.equal(requests.length, 1);
  assert.equal(button.disabled, true);
  assert.equal(button.textContent, '下载中…');
  requests[0].response.resolve(reply({}, 502));
  await downloading;
  assert.equal(button.disabled, false);
  assert.equal(button.textContent, '下载文件');
  assert.match(notices.at(-1)[0], /HTTP 502/);
});


test('stage budget bypass button submits a round-only exemption with optimistic feedback', async () => {
  const requests = [];
  const checkpoint = {kind: 'hop_limit_guard', hop_limit_kind: 'stage_budget', checkpoint_id: 'stage-1', next_role_mention: 'coder'};
  const task = {session_id: 'stage-session', status: 'paused_checkpoint', team: {enabled: true, status: 'paused_checkpoint', checkpoint}};
  const {context, document} = legacy(['teams.js'], {
    tasks: [task], selected: 'stage-session',
    fetch(_url, init) {
      const response = deferred();
      requests.push({response, body: JSON.parse(init.body)});
      return response.promise;
    },
  });
  const card = context.renderTeamEventCard({role: 'assistant', team_meta: {
    ...checkpoint, kind: 'checkpoint', checkpoint_kind: checkpoint.kind,
  }}, 'stage-session');
  document.body.append(card);
  const bypass = card.find(el => el.dataset.action === 'bypass-stage-budget');
  const primary = card.find(el => el.tagName === 'button' && el.textContent === '放行继续执行（@coder）');
  assert.ok(primary);
  assert.ok(bypass);
  const pending = bypass.click();
  assert.equal(bypass.textContent, '本轮免拦继续中…');
  assert.equal(bypass.disabled, true);
  assert.deepEqual(requests[0].body, {action: 'continue_checkpoint', note: '', bypass_stage_budget: true, checkpoint_id: 'stage-1'});
  requests[0].response.resolve(reply({error: 'test rollback'}, 409));
  await pending;
  assert.equal(bypass.textContent, '本轮不再拦截');
  const continuing = primary.click();
  assert.equal(Object.hasOwn(requests[1].body, 'bypass_stage_budget'), false);
  requests[1].response.resolve(reply({team: {...task.team, status: 'running', checkpoint: null}}));
  await continuing;
});
