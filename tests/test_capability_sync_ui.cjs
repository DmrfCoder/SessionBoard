'use strict';

const assert = require('node:assert/strict');
const {test} = require('node:test');

const API = '/api/capability-sync';
const UNSAFE = '<img src=x onerror=alert(1)>';

function fixtureDocument() {
  class Element {
    constructor(tag) {
      this.tag = tag;
      this.children = [];
      this.dataset = {};
      this.attributes = new Map();
      this.classList = {add() {}, remove() {}};
      this.listeners = new Map();
    }
    set innerHTML(_value) { assert.fail('HTML sink used'); }
    set textContent(value) { this.replaceChildren(); this.text = String(value); }
    get textContent() { return (this.text || '') + this.children.map(child => child.textContent).join(''); }
    get firstChild() { return this.children[0]; }
    removeChild(child) { child.remove(); }
    get firstElementChild() { return this.children[0]; }
    setAttribute(key, value) { this.attributes.set(key, String(value)); }
    getAttribute(key) { return this.attributes.get(key); }
    addEventListener(type, callback) { this.listeners.set(type, callback); }
    removeEventListener(type) { this.listeners.delete(type); }
    append(...children) {
      for (const child of children) {
        child.parent = this;
        this.children.push(child);
      }
    }
    replaceChildren(...children) { this.children = []; this.text = ''; this.append(...children); }
    remove() { this.parent.children = this.parent.children.filter(child => child !== this); }
    showModal() { this.open = true; }
    close() { this.open = false; }
    focus() { doc.activeElement = this; }
    query(predicate) { return this.all(predicate)[0]; }
    all(predicate) {
      return [...(predicate(this) ? [this] : []), ...this.children.flatMap(child => child.all(predicate))];
    }
    fire(type) { return this.listeners.get(type)?.({target: this, preventDefault() {}}); }
    click() { assert.ok(!this.disabled && !this.hidden); return this.fire('click'); }
    change(value) {
      this.checked = value;
      this.value = value;
      this.fire('input');
      return this.fire('change');
    }
  }
  const doc = new Element('document');
  doc.body = new Element('body');
  doc.append(doc.body);
  doc.createElement = tag => new Element(tag);
  doc.createTextNode = text => Object.assign(new Element('text'), {text});
  doc.getElementById = id => doc.query(node => node.id === id);
  return doc;
}

const available = {available: true, version: 'abcdef0123456789', files_synced: '1234567890abcdef'};
const state = () => ({
  config: {enabled: true, auto_sync: true, repos: {
    company: {enabled: true, url: 'ssh://company.example/capabilities', branch: 'main'},
    personal: {enabled: false, url: 'ssh://private.example/user', branch: 'main'},
  }},
  repos: {company: available, personal: {available: false, version: 'private-version'}},
  devices: [{
    device_id: 'device', name: UNSAFE, arch: 'arm64', heartbeat_at: 1700000000,
    repos: {company: available, personal: {...available, version: 'private-version'}},
    host_reload_boundary: {codex: {skill: {boundary: 'new_session'}}},
    skills: [{name: 'visible-skill', scope: 'company', status: 'synced', reason: '开发机上已同步'}],
    plugins: [{name: 'private-plugin', scope: 'personal', status: 'synced'}],
    clis: [{name: 'Company CLI', scope: 'company', status: 'failed', reason: '登录过期'}],
  }, {device_id: 'private', name: 'private-device', repos: {personal: available}}],
  quarantine: {one: {id: 'one', name: UNSAFE, reason: 'unattributed'}},
  conflicts: [{id: 'two', name: '有冲突 Skill', scope: 'company'}, {name: 'private-conflict', scope: 'personal'}],
  dedup: {duplicate_count: 3, released_bytes: 2048, backup_path: '/tmp/backup'},
  inventory: {clis: [{name: 'Company CLI', scope: 'company', status: 'failed'}]},
  history: {company: [{commit: 'abcd123400000000012345678901234567890123', subject: '同步改动'}]},
});

async function fixture({guest = false, remote = false, relay = false} = {}) {
  const {createCapabilitySync} = await import('../web/src/capability-sync/index.js');
  const {createCapabilitySyncTab} = await import('../web/src/settings/capability-sync-tab.js');
  const doc = fixtureDocument();
  const button = doc.createElement('button');
  const badge = doc.createElement('span');
  button.append(badge);
  doc.body.append(button);
  const calls = [];
  const status = state();
  const respond = (result, statusCode = 200) => ({
    ok: statusCode < 400, status: statusCode, json: async () => structuredClone(result),
  });
  const net = {
    transport: {},
    async request(path, opts) {
      const data = opts.body && JSON.parse(opts.body);
      calls.push({path, method: opts.method, data});
      if (path === `${API}/status`) return respond({status});
      if (path === `${API}/assets`) return respond({inventory: status.inventory, quarantine: status.quarantine});
      if (path === `${API}/config`) Object.assign(status.config, data);
      if (path === `${API}/repos/probe`) return respond({ok: false, pull_ok: true,
        push_ok: false, status_read_ok: true, status_write_ok: true, write_verified: false,
        branch_protected: true, suggested_sync_branch: 'tower-sync'});
      if (path === `${API}/inventory/scan`) return respond({ok: true, preview_id: 'preview', inventory: {
        suggestions: {
          company: [{name: '准备纳管', kind: 'skill', entries: [{tree_hash: 'hash'}]},
            {name: '托管 Skill', kind: 'skill', reason: 'canonical_repo', entries: [{is_symlink: true}]}],
          personal: [{name: '个人 Skill', kind: 'skill', entries: [{tree_hash: 'hash'}]}],
        },
        duplicate_groups: [{name: '重复项', physical_count: 2}],
      }});
      return respond({ok: true});
    },
  };
  const isGuest = () => guest;
  const isRemote = () => remote;
  const board = createCapabilitySync({net, document: doc, isGuest, isRemote});
  const dialog = () => doc.getElementById('capability-sync-dialog');
  const control = (label, root = dialog()) => {
    const result = root.query(node => node.tag === 'button' && node.textContent === label);
    assert.ok(result, label);
    return result;
  };
  const tab = id => dialog().query(node => node.dataset.tab === id).click();
  const lastWrite = () => calls.filter(call => call.method !== 'GET').at(-1);
  await board.bindBoard({button, badge});
  return {doc, net, status, dialog, board, button, badge, control, tab, lastWrite, calls, respond,
    setGuest(value) { guest = value; }, setRemote(value) { remote = value; },
    createSettings: () => createCapabilitySyncTab({net, doc, capabilitySync: board, isGuest, isRemote, isRelay: relay})};
}

test('board opens and closes, updates badge, and guests get no requests or dialog', async () => {
  const f = await fixture();
  assert.equal(f.badge.textContent, '2');
  f.button.focus();
  await f.button.click();
  assert.equal(f.dialog().open, true);
  f.control('关闭').click();
  assert.equal(f.dialog().open, false);
  assert.equal(f.doc.activeElement, f.button);
  await f.board.open();
  f.setGuest(true);
  const before = f.calls.length;
  await f.board.refresh();
  assert.equal(f.button.hidden, true);
  assert.equal(f.badge.hidden, true);
  assert.equal(f.dialog(), undefined);
  await f.board.open();
  assert.equal(f.calls.length, before);
  f.board.destroy();
  assert.equal(f.button.listeners.has('click'), false);
});

test('one-repo matrix keeps file versions separate from host reload and redacts unavailable repo', async () => {
  const f = await fixture();
  await f.board.open('overview');
  const table = f.dialog().query(node => node.tag === 'table');
  assert.match(table.textContent, /公司工作包/);
  assert.doesNotMatch(table.textContent, /宿主生效边界/);
  assert.doesNotMatch(table.textContent, /1234567890ab/);
  assert.doesNotMatch(table.textContent, /Codex Skill · 新会话生效/);
  assert.match(table.textContent, /未接入 \/ 不可见/);
  assert.doesNotMatch(f.dialog().textContent, /private-version|private-device|private-plugin/);
  f.control(UNSAFE).click();
  assert.match(f.dialog().textContent, /单机详情/);
  assert.match(f.dialog().textContent, /登录过期/);
  assert.doesNotMatch(f.dialog().textContent, /private-plugin/);
  await f.control('立即同步').click();
  assert.deepEqual(f.lastWrite(), {method: 'POST', path: `${API}/sync`, data: {scope: 'company'}});
});

test('renders the per-repository device payload and hides unavailable details', async () => {
  const f = await fixture();
  f.status.devices = [{
    device_id: 'device', device_name: '研发 Mac', arch: 'arm64', timestamp: 1700000000000,
    repos: {company: {...available, skills_count: 2, plugins_count: 1, projection_ok: true,
      cli_health: {outdated: 1}, host_reload_boundary: {claude: {skill: {boundary: 'reload'}}}}},
  }];
  await f.board.open();
  assert.match(f.dialog().textContent, /研发 Mac/);
  assert.match(f.dialog().textContent, /2 Skill · 1 插件/);
  assert.match(f.dialog().textContent, /待升级 1/);
  assert.doesNotMatch(f.dialog().query(node => node.tag === 'table').textContent, /Claude Skill/);
  f.control('研发 Mac').click();
  assert.match(f.dialog().textContent, /Claude Skill · 刷新后生效/);
  assert.match(f.dialog().textContent, /该电脑尚未上报逐项状态/);
});

test('assets resolve quarantine and conflicts, run dedup and align CLI', async () => {
  const f = await fixture();
  await f.board.open('assets');
  assert.match(f.dialog().textContent, /未标注归属仓库，请选择归公司仓或个人仓/);
  assert.doesNotMatch(f.dialog().textContent, /unattributed/);
  assert.match(f.dialog().textContent, /2.0 KB/);
  assert.match(f.dialog().textContent, /\/tmp\/backup/);
  assert.equal(f.control('归个人仓').disabled, true);
  await f.control('归公司仓').click();
  assert.deepEqual(f.lastWrite(), {method: 'POST', path: `${API}/quarantine/resolve`, data: {name: UNSAFE, scope: 'company'}});
  await f.control('忽略').click();
  assert.equal(f.lastWrite().data.action, 'ignore');
  await f.control('一键收敛清理（仅留 Tower 唯一源）').click();
  assert.equal(f.lastWrite().path, `${API}/dedup`);
  await f.control('采用远端').click();
  assert.deepEqual(f.lastWrite().data, {asset: 'two', scope: 'company', strategy: 'remote'});
  f.control('保留本机覆盖远端').click();
  assert.equal(f.lastWrite().data.strategy, 'remote');
  await f.control('确认执行').click();
  assert.deepEqual(f.lastWrite(), {method: 'POST', path: `${API}/conflicts/resolve`,
    data: {asset: 'two', scope: 'company', strategy: 'local'}});
  await f.control('体检并对齐 CLI').click();
  assert.deepEqual(f.lastWrite(), {method: 'POST', path: `${API}/cli/align`, data: {apply_changes: true}});
  f.control('＋ 新建 Skill').click();
  const form = f.dialog().query(node => node.tag === 'form');
  form.query(node => node.tag === 'select').change('company');
  form.query(node => node.tag === 'input').change('new-skill');
  form.query(node => node.tag === 'textarea').change('# New skill');
  await form.fire('submit');
  assert.deepEqual(f.lastWrite(), {method: 'POST', path: `${API}/skills/create`,
    data: {scope: 'company', name: 'new-skill', content: '# New skill'}});
});

test('displaced Skill copies show backup status and resolve with explicit choices', async () => {
  const f = await fixture();
  f.status.dedup.divergent_conflicts = [
    {name: 'old-copy', host: 'codex'},
    {name: 'displaced-copy', host: 'claude', displaced: true},
    {name: 'remaining-copy', host: 'trae', displaced: false},
  ];
  f.status.conflicts.push({
    name: 'displaced-copy', asset: 'skills/displaced-copy', scope: 'company', kind: 'divergent_local_displaced',
  });
  await f.board.open('assets');
  for (const copy of ['old-copy · codex', 'displaced-copy · claude']) {
    assert.ok(f.dialog().textContent.includes(`已移出差异副本并收敛至唯一源 · ${copy}（原件已备份至宿主目录外）`));
  }
  assert.match(f.dialog().textContent, /保留差异副本 · remaining-copy · trae/);
  const resolve = (strategy) => ({
    path: `${API}/conflicts/resolve`, method: 'POST',
    data: {asset: 'skills/displaced-copy', scope: 'company', strategy},
  });
  await f.control('保持 Tower 唯一源').click();
  assert.deepEqual(f.lastWrite(), resolve('remote'));
  f.control('用移出备份覆盖 Tower').click();
  assert.deepEqual(f.lastWrite(), resolve('remote'));
  await f.control('确认执行').click();
  assert.deepEqual(f.lastWrite(), resolve('local'));
});

test('setup probes unsaved settings, previews initialization, confirms rollback and uninstall', async () => {
  const f = await fixture();
  await f.board.open('setup');
  const repoInput = f.dialog().query(node => node.value === 'ssh://company.example/capabilities');
  repoInput.change('ssh://company.example/updated');
  await f.control('检测仓库权限').click();
  assert.deepEqual(f.lastWrite().data, {scope: 'company', url: 'ssh://company.example/updated', branch: 'main'});
  assert.match(f.dialog().textContent, /拉取 · 通过/);
  assert.match(f.dialog().textContent, /推送 · 未通过/);
  assert.match(f.dialog().textContent, /状态分支写入 · 试推通过/);
  assert.match(f.dialog().textContent, /同步分支受保护/);
  await f.control('保存设置').click();
  assert.equal(f.lastWrite().method, 'PUT');
  assert.equal(f.lastWrite().data.repos.company.url, 'ssh://company.example/updated');

  await f.control('扫描并预览分仓').click();
  assert.match(f.dialog().textContent, /托管 Skill已纳入该仓库/);
  assert.ok(f.dialog().query(node => node.textContent === '托管 Skill 的目标仓库' && node.className === 'sr-only'));
  assert.match(f.dialog().textContent, /准备纳管/);
  assert.match(f.dialog().textContent, /1 组重复 Skill/);
  const personalTarget = f.dialog().query(node => node.tag === 'label'
    && node.textContent.startsWith('个人 Skill 的目标仓库')).query(node => node.tag === 'select');
  assert.equal(personalTarget.value, '');
  assert.equal(personalTarget.query(node => node.tag === 'option' && node.value === 'personal').disabled, true);
  await f.control('初始化并自动去重清理').click();
  assert.equal(f.lastWrite().data.preview_id, 'preview');
  assert.deepEqual(f.lastWrite().data.assignments, [{scope: 'company', name: '准备纳管', kind: 'skill'}]);
  f.control('安全回滚到此版本').click();
  await f.control('确认执行').click();
  assert.deepEqual(f.lastWrite(), {method: 'POST', path: `${API}/rollback`,
    data: {scope: 'company', commit_sha: f.status.history.company[0].commit}});
  f.control('停用并清理由 Tower 管理的快捷入口').click();
  assert.equal(f.lastWrite().path, `${API}/rollback`);
  f.control('取消').click();
  assert.equal(f.dialog().query(node => node.textContent === '确认执行'), undefined);
  f.control('停用并清理由 Tower 管理的快捷入口').click();
  await f.control('确认执行').click();
  assert.equal(f.lastWrite().path, `${API}/uninstall`);
});

test('shows the friendly backend message ahead of the error code', async () => {
  const f = await fixture();
  await f.board.open('assets');
  const request = f.net.request;
  f.net.request = (path, opts) => path === `${API}/dedup`
    ? Promise.resolve(f.respond({ok: false, error: 'safety_gate', message: '本次改动被同步门禁拦截'}, 409))
    : request(path, opts);
  await f.control('一键收敛清理（仅留 Tower 唯一源）').click();
  const feedback = f.dialog().query(node => node.dataset.tone === 'error');
  assert.equal(feedback.textContent, '本次改动被同步门禁拦截');
  assert.doesNotMatch(f.dialog().textContent, /safety_gate/);
});

test('setup submits only selected assignments and resets choices on a fresh scan', async () => {
  const f = await fixture();
  f.status.config.repos.personal.enabled = true;
  await f.board.open('setup');
  const request = f.net.request;
  const asset = (name, kind) => ({name, kind, entries: [{tree_hash: 'hash'}]});
  f.net.request = async (path, opts) => {
    if (path !== `${API}/inventory/scan`) return request(path, opts);
    return f.respond({ok: true, preview_id: 'assignable', inventory: {suggestions: {
      company: [asset(UNSAFE, 'skill'), asset('本地插件', 'plugin'), asset('AGENTS.md', 'rule')],
      personal: [asset('CLAUDE.md', 'rule'), asset('GEMINI.md', 'rule')],
      upstream_cli: [asset('上游 Skill', 'skill')],
    }}});
  };
  const assignment = name => f.dialog().query(node => node.tag === 'label'
    && node.textContent.startsWith(`${name} 的目标仓库`))?.query(node => node.tag === 'select');
  const scan = () => f.control('扫描并预览分仓').click();
  await scan();
  assert.equal(assignment('上游 Skill'), undefined);
  assert.equal(assignment(UNSAFE).value, 'company');
  assert.equal(assignment('本地插件').value, 'company');
  for (const name of ['AGENTS.md', 'CLAUDE.md', 'GEMINI.md']) assert.equal(assignment(name).value, '');
  assignment(UNSAFE).change('personal');
  assignment('本地插件').change('');
  await scan();
  assert.equal(assignment(UNSAFE).value, 'company');
  assert.equal(assignment('本地插件').value, 'company');
  assignment(UNSAFE).change('personal');
  assignment('本地插件').change('');
  f.tab('assets');
  f.tab('setup');
  assert.equal(assignment(UNSAFE).value, 'personal');
  assert.equal(assignment('本地插件').value, '');
  await f.control('初始化并自动去重清理').click();
  assert.equal(f.lastWrite().path, `${API}/initialize`);
  assert.equal(f.lastWrite().data.preview_id, 'assignable');
  assert.deepEqual(f.lastWrite().data.assignments, [{scope: 'personal', name: UNSAFE, kind: 'skill'}]);
});

test('remote owner can write but old controls cannot write after switching transport', async () => {
  const f = await fixture();
  await f.board.open('assets');
  const oldButton = f.control('归公司仓');
  f.setRemote(true);
  f.net.transport = {};
  await oldButton.fire('click');
  await f.board.refresh();
  assert.match(f.dialog().textContent, /远程管理.*目标电脑/);
  assert.doesNotMatch(f.dialog().textContent, /远程只读/);
  assert.equal(f.control('归公司仓').disabled, false);
  assert.equal(f.control('一键收敛清理（仅留 Tower 唯一源）').disabled, false);
  assert.match(f.dialog().textContent, /\/tmp\/backup/);
  assert.equal(f.lastWrite(), undefined);
  await f.control('归公司仓').click();
  assert.equal(f.lastWrite().path, `${API}/quarantine/resolve`);
  f.tab('setup');
  assert.equal(f.control('保存设置').disabled, false);
  assert.ok(f.dialog().query(node => node.value === f.status.config.repos.personal.url));
  await f.control('保存设置').click();
  assert.equal(f.lastWrite().path, `${API}/config`);
});

test('late status response from a previous computer is discarded', async () => {
  const f = await fixture();
  let complete;
  const normalRequest = f.net.request;
  f.net.request = () => new Promise(resolve => { complete = resolve; });
  const pending = f.board.open();
  f.net.transport = {};
  f.net.request = normalRequest;
  await f.board.refresh();
  complete(f.respond({status: {...state(), devices: [{
    device_id: 'previous', name: '旧电脑', repos: {company: available},
  }]}}));
  await pending;
  assert.doesNotMatch(f.dialog().textContent, /旧电脑/);
  f.control(UNSAFE).click();
  assert.match(f.dialog().textContent, /arm64/);
});

test('device switch clears the badge and cancels the old read without waiting for the new read', async () => {
  const f = await fixture();
  const listeners = [];
  await f.board.bindBoard({
    button: f.button, badge: f.badge,
    computers: {subscribeSwitch(listener) { listeners.push(listener); }},
  });
  assert.equal(f.badge.textContent, '2');

  const requests = [];
  f.net.request = (_path, {signal}) => new Promise(resolve => requests.push({signal, resolve}));
  const previous = f.board.refresh();
  f.net.transport = {};
  f.setRemote(true);
  let switched = false;
  listeners.push(() => { switched = true; });

  try {
    for (const listener of listeners) {
      assert.equal(listener(), undefined);
    }
    assert.equal(switched, true);
    assert.equal(requests[0].signal.aborted, true);
    assert.equal(requests.length, 1);
    assert.equal(f.button.hidden, true);
    assert.equal(f.badge.hidden, true);
    assert.equal(f.badge.textContent, '0');
    await Promise.resolve();
    assert.equal(requests[1].signal.aborted, false);
    requests[0].resolve(f.respond({status: f.status}));
    await previous;
    assert.equal(f.badge.hidden, true);
  } finally {
    f.board.destroy();
  }
});

test('settings tab reflects switches and launches the board, and hides from guests', async () => {
  const f = await fixture();
  f.status.config.enabled = false;
  f.status.quarantine = [];
  f.status.conflicts = [];
  await f.board.refresh();
  assert.equal(f.button.hidden, true);
  assert.equal(f.badge.hidden, true);
  const settings = f.createSettings();
  const root = f.doc.createElement('div');
  await settings.mount(root);
  assert.match(root.textContent, /公司工作包/);
  assert.match(root.textContent, /未接入 \/ 不可见/);
  await f.control('打开多机同步看板', root).click();
  assert.equal(f.dialog().open, true);
  const toggle = () => root.query(node => node.tag === 'input');
  assert.equal(toggle().checked, false);
  await toggle().change(true);
  assert.equal(f.button.hidden, false);
  assert.equal(f.badge.hidden, true);
  await toggle().change(false);
  assert.deepEqual(f.lastWrite(), {method: 'PUT', path: `${API}/config`, data: {enabled: false}});
  assert.equal(toggle().checked, false);
  assert.equal(f.button.hidden, true);
  f.status.quarantine = [{name: '待归类'}];
  await f.board.refresh();
  assert.equal(f.button.hidden, false);
  assert.equal(f.badge.textContent, '1');
  f.setRemote(true);
  await settings.refresh();
  assert.equal(toggle().disabled, false);
  await toggle().change(true);
  assert.equal(f.lastWrite().path, `${API}/config`);
  f.setGuest(true);
  await settings.refresh();
  assert.equal(root.hidden, true);
  assert.equal(root.textContent, '');
  settings.destroy();
});


test('settings modal includes capability sync for owners and closes when opening the board', async () => {
  const {createSettings} = await import('../web/src/settings/index.js');
  const f = await fixture();
  let guest = false;
  const modal = createSettings({
    net: f.net, document: f.doc, capabilitySync: f.board, isGuest: () => guest,
  });
  await modal.open('capability-sync');
  assert.ok(f.doc.body.query(node => node.dataset.settingsTab === 'capability-sync'));
  await f.control('打开多机同步看板', f.doc.body).click();
  assert.equal(modal.isOpen(), false);
  assert.equal(f.dialog().open, true);
  f.board.close();
  guest = true;
  await modal.open('capability-sync');
  assert.equal(f.doc.body.query(node => node.dataset.settingsTab === 'capability-sync'), undefined);
  modal.close();
});

test('settings background refresh preserves a slow initial read and silently refreshes loaded state', async () => {
  const f = await fixture();
  const settings = f.createSettings();
  const root = f.doc.createElement('div');
  let complete, signal, requests = 0;
  f.net.request = (_path, options) => {
    requests++;
    signal = options.signal;
    return new Promise(resolve => { complete = resolve; });
  };
  const initial = settings.mount(root);
  for (let i = 0; i < 5; i++) await settings.refresh({background: true});
  assert.equal(requests, 1);
  assert.equal(signal.aborted, false);
  assert.match(root.textContent, /正在读取同步状态/);
  complete(f.respond({status: f.status}));
  await initial;
  assert.doesNotMatch(root.textContent, /待加载|正在读取同步状态/);
  assert.equal(root.query(node => node.tag === 'input').disabled, false);
  const background = settings.refresh({background: true});
  assert.doesNotMatch(root.textContent, /待加载|正在读取同步状态/);
  complete(f.respond({status: f.status}));
  await background;
  settings.destroy();
});

test('settings timeout ends loading and retry recovers', async () => {
  const f = await fixture();
  const settings = f.createSettings();
  const root = f.doc.createElement('div');
  const normal = f.net.request;
  const timer = globalThis.setTimeout;
  globalThis.setTimeout = (callback, ms, ...args) => timer(callback, ms === 15000 ? 5 : ms, ...args);
  try {
    f.net.request = () => new Promise(() => {});
    await settings.mount(root);
    assert.match(root.textContent, /能力同步状态读取超时，请点击重试/);
    assert.doesNotMatch(root.textContent, /正在读取同步状态/);
    f.net.request = normal;
    await f.control('重新加载', root).click();
    assert.doesNotMatch(root.textContent, /待加载|超时|重新加载/);
    assert.equal(root.query(node => node.tag === 'input').disabled, false);
  } finally {
    globalThis.setTimeout = timer;
    settings.destroy();
  }
});

test('board background refresh does not cancel an in-flight read; explicit refresh does', async () => {
  const f = await fixture();
  const normal = f.net.request;
  let complete, signal, requests = 0;
  f.net.request = (path, options) => {
    if (path === `${API}/assets`) return normal(path, options);
    requests++;
    signal = options.signal;
    return new Promise(resolve => { complete = resolve; });
  };
  const initial = f.board.open();
  for (let i = 0; i < 5; i++) await f.board.refresh({background: true});
  assert.equal(requests, 1);
  assert.equal(signal.aborted, false);
  complete(f.respond({status: f.status}));
  await initial;
  const pending = f.board.refresh();
  f.net.request = normal;
  await f.board.refresh();
  assert.equal(signal.aborted, true);
  await pending;
  f.board.destroy();
});

test('capability request times out even if transport ignores abort and links read-only tab cancellation', async () => {
  const {requestCapabilitySync} = await import('../web/src/capability-sync/index.js');
  const tab = new AbortController();
  let signal, requests = 0;
  const net = {transport: {}, settingsSignal: tab.signal, request(_path, options) {
    requests++;
    signal = options.signal;
    return new Promise(() => {});
  }};
  await assert.rejects(requestCapabilitySync(net, 'status', {timeoutMs: 5}), /能力同步状态读取超时，请点击重试/);
  assert.equal(signal.aborted, true);
  const read = requestCapabilitySync(net, 'status');
  tab.abort();
  await assert.rejects(read, {name: 'AbortError'});
  const before = requests;
  await assert.rejects(requestCapabilitySync(net, 'status'), {name: 'AbortError'});
  assert.equal(requests, before);
  await assert.rejects(requestCapabilitySync(net, 'sync', {data: {}, timeoutMs: 5}), /能力同步操作超时，请刷新查看最新状态/);
});

for (const mode of ['remote', 'relay']) test(`${mode} owner settings enable writes and guests remain blocked`, async () => {
  const f = await fixture({remote: mode === 'remote', relay: mode === 'relay'});
  const settings = f.createSettings();
  const root = f.doc.createElement('div');
  await settings.mount(root);
  assert.match(root.textContent, /远程管理.*目标电脑/);
  assert.doesNotMatch(root.textContent, /远程只读/);
  const toggle = root.query(node => node.tag === 'input');
  assert.equal(toggle.disabled, false);
  await toggle.change(false);
  assert.deepEqual(f.lastWrite(), {method: 'PUT', path: `${API}/config`, data: {enabled: false}});
  f.setGuest(true);
  const calls = f.calls.length;
  await toggle.change(true);
  await settings.refresh();
  await f.board.open();
  await f.board.refresh();
  assert.equal(root.hidden, true);
  assert.equal(f.button.hidden, true);
  assert.equal(f.calls.length, calls);
  settings.destroy();
});

test('remote owner can initialize, dedup, resolve conflicts, align CLI, create skills and confirm destructive operations', async () => {
  const f = await fixture({remote: true});
  f.status.config.repos.personal.enabled = true;
  await f.board.open('overview');
  await f.control('立即同步').click();
  assert.equal(f.lastWrite().path, `${API}/sync`);
  f.tab('setup');
  assert.match(f.dialog().textContent, /远程管理.*目标电脑/);
  const input = f.dialog().query(node => node.value === f.status.config.repos.company.url);
  assert.equal(input.disabled, false);
  input.change('ssh://company.example/remote');
  await f.control('检测仓库权限').click();
  assert.equal(f.lastWrite().path, `${API}/repos/probe`);
  await f.control('保存设置').click();
  await f.control('扫描并预览分仓').click();
  assert.equal(f.lastWrite().path, `${API}/inventory/scan`);
  await f.control('初始化并自动去重清理').click();
  assert.equal(f.lastWrite().path, `${API}/initialize`);
  f.control('安全回滚到此版本').click();
  await f.control('确认执行').click();
  assert.equal(f.lastWrite().path, `${API}/rollback`);
  f.tab('assets');
  assert.match(f.dialog().textContent, /\/tmp\/backup/);
  await f.control('一键收敛清理（仅留 Tower 唯一源）').click();
  assert.equal(f.lastWrite().path, `${API}/dedup`);
  f.control('保留本机覆盖远端').click();
  await f.control('确认执行').click();
  assert.equal(f.lastWrite().path, `${API}/conflicts/resolve`);
  await f.control('体检并对齐 CLI').click();
  assert.equal(f.lastWrite().path, `${API}/cli/align`);
  f.control('＋ 新建 Skill').click();
  const form = f.dialog().query(node => node.tag === 'form');
  form.query(node => node.tag === 'select').change('company');
  form.query(node => node.tag === 'input').change('remote-skill');
  form.query(node => node.tag === 'textarea').change('# Skill');
  await form.fire('submit');
  assert.equal(f.lastWrite().path, `${API}/skills/create`);
  f.tab('setup');
  f.control('停用并清理由 Tower 管理的快捷入口').click();
  await f.control('确认执行').click();
  assert.equal(f.lastWrite().path, `${API}/uninstall`);
  const stale = f.control('扫描并预览分仓');
  f.setGuest(true);
  const count = f.calls.length;
  await stale.fire('click');
  await f.board.refresh();
  assert.equal(f.calls.length, count);
  assert.equal(f.dialog(), undefined);
});

test('catalogue shows readable descriptions, filters locally, and hides empty chores and creation form', async () => {
  const f = await fixture();
  f.status.quarantine = []; f.status.conflicts = []; f.status.dedup = {duplicate_count: 0};
  f.status.repos.personal = available;
  f.status.inventory = {
    skills: [{name: 'alpha', title: '实验助手', scope: 'company', version: 'abcdef', summary: '创建实验', description: '创建实验并检查参数，然后提交审批'},
      {name: 'beta', scope: 'personal', summary: '制作图片', version: 'abcdef'}],
    plugins: [{name: 'plugin', scope: 'personal', summary: '浏览器调试', status: 'error', reason: 'unmanaged_plugin'}],
    clis: [{name: 'git', scope: 'personal', summary: '管理版本', status: 'ready'}],
  };
  await f.board.open('assets');
  assert.match(f.dialog().textContent, /已收敛至唯一源/);
  for (const label of ['本地存量重复 Skill', '待归类隔离区', '同步冲突'])
    assert.equal(f.dialog().query(n => n.tag === 'h3' && n.textContent === label), undefined);
  assert.equal(f.dialog().query(n => n.tag === 'form'), undefined);
  assert.match(f.dialog().textContent, /实验助手.*alpha/);
  assert.match(f.dialog().textContent, /目标电脑已有同名插件且内容不同/);
  assert.doesNotMatch(f.dialog().textContent, /unmanaged_plugin/);
  f.control('展开完整说明').click();
  assert.match(f.dialog().textContent, /然后提交审批/);
  f.control('收起').click();
  assert.doesNotMatch(f.dialog().textContent, /然后提交审批/);
  const search = () => f.dialog().query(n => n.tag === 'input' && n.type === 'search');
  search().value = '图片'; search().fire('input');
  assert.match(f.dialog().textContent, /制作图片/);
  assert.doesNotMatch(f.dialog().textContent, /实验助手/);
  search().value = ''; search().fire('input');
  f.control('公司工作包 (1)').click();
  assert.match(f.dialog().textContent, /实验助手/);
  assert.doesNotMatch(f.dialog().textContent, /制作图片/);
  f.control('插件 (1)').click();
  assert.match(f.dialog().textContent, /没有匹配的能力/);
  f.control('清除筛选').click();
  assert.match(f.dialog().textContent, /浏览器调试/);
  f.control('＋ 新建 Skill').click();
  assert.ok(f.dialog().query(n => n.tag === 'form'));
  f.control('＋ 新建 Skill').click();
  assert.equal(f.dialog().query(n => n.tag === 'form'), undefined);
});

test('overview keeps versions and loading boundaries in collapsed technical details and jumps to scoped catalogue', async () => {
  const f = await fixture();
  f.status.host_reload_boundary = {codex: {skill: {boundary: 'new_session'}}};
  f.status.inventory.skills = [{name: 'work', scope: 'company', summary: '工作能力'}, {name: 'hidden', scope: 'personal', summary: '私人能力'}];
  await f.board.open('overview');
  const table = f.dialog().query(n => n.tag === 'table');
  assert.equal(table.query(n => n.tag === 'thead').all(n => n.tag === 'th').length, 6);
  assert.doesNotMatch(table.textContent, /abcdef|123456|生效边界/);
  const tech = f.dialog().query(n => n.tag === 'details' && n.textContent.includes('技术详情'));
  assert.ok(tech);
  assert.ok(!tech.open);
  assert.match(tech.textContent, /abcdef012345/);
  tech.open = true;
  assert.match(tech.textContent, /新会话生效/);
  f.control('查看能力').click();
  assert.match(f.dialog().textContent, /工作能力/);
  assert.doesNotMatch(f.dialog().textContent, /私人能力/);
  f.net.transport = {};
  await f.board.refresh();
  assert.equal(f.dialog().query(n => n.tag === 'button' && n.textContent === '全部来源 (2)').getAttribute('aria-pressed'), 'true');
});


test('closed board polls only status; open board loads real asset metadata and falls back safely', async () => {
  const f = await fixture();
  assert.ok(f.calls.length);
  assert.ok(f.calls.every(call => call.path === `${API}/status`));
  await f.board.refresh();
  assert.equal(f.calls.some(call => call.path === `${API}/assets`), false);
  const normal = f.net.request;
  f.net.request = (path, opts) => path === `${API}/assets` ? f.respond({inventory: {
    skills: [{name: 'asset-only', scope: 'company', title: '真正的功能名', summary: '功能摘要',
      description: '功能摘要，以及从真实资产提取的完整说明', hosts: ['codex'], status: 'synced'}],
  }, quarantine: []}) : normal(path, opts);
  await f.board.open('assets');
  assert.match(f.dialog().textContent, /真正的功能名.*asset-only/);
  assert.match(f.dialog().textContent, /功能摘要/);
  assert.doesNotMatch(f.dialog().textContent, /真实资产提取/);
  f.control('展开完整说明').click();
  assert.match(f.dialog().textContent, /真实资产提取/);
  f.control('收起').click();
  assert.doesNotMatch(f.dialog().textContent, /真实资产提取/);
  f.net.request = (path, opts) => path === `${API}/assets` ? f.respond({ok: false}, 404) : normal(path, opts);
  await f.board.refresh();
  assert.match(f.dialog().textContent, /Company CLI/);
  assert.doesNotMatch(f.dialog().textContent, /请求失败/);
  f.board.destroy();
});

test('overview sync pills show tones and hover version without leaking hidden repo', async () => {
  const f = await fixture();
  f.status.devices.push({device_id: 'pending', name: '待同步电脑', repos: {company: {...available, files_synced: ''}}});
  await f.board.open();
  const table = f.dialog().query(n => n.tag === 'table');
  const synced = table.query(n => n.tag === 'span' && n.textContent === '已同步');
  assert.equal(synced.dataset.tone, 'ok');
  assert.equal(synced.getAttribute('title'), '1234567890ab');
  assert.equal(table.query(n => n.tag === 'span' && n.textContent === '待同步').dataset.tone, 'warn');
  const unavailable = table.query(n => n.tag === 'span' && n.textContent === '未接入 / 不可见');
  assert.equal(unavailable.dataset.tone, 'neutral');
  assert.equal(unavailable.getAttribute('title'), undefined);
  f.board.destroy();
});

test('creation offers cancel and collapses form after success; item metadata stays on left', async () => {
  const f = await fixture();
  await f.board.open('assets');
  const entry = f.dialog().query(n => n.className === 'cap-sync-item' && n.textContent.includes('未标注归属'));
  assert.ok(entry.children[0].query(n => n.className === 'cap-sync-item-meta'));
  assert.ok(!entry.children.slice(1).some(n => n.tag === 'p'));
  f.control('＋ 新建 Skill').click();
  f.control('取消').click();
  assert.equal(f.dialog().query(n => n.tag === 'form'), undefined);
  f.control('＋ 新建 Skill').click();
  const form = f.dialog().query(n => n.tag === 'form');
  form.query(n => n.tag === 'select').change('company');
  form.query(n => n.tag === 'input').change('new-skill');
  form.query(n => n.tag === 'textarea').change('skill content');
  await form.fire('submit');
  assert.equal(f.dialog().query(n => n.tag === 'form'), undefined);
  f.board.destroy();
});


test('local sync stays visible while status publication errors are explained without codes', async () => {
  const f = await fixture();
  f.status.device_id = f.status.devices[0].device_id;
  f.status.repos.company = {...available, status_publish_error: 'branch_protected'};
  f.status.devices[0].repos.company = {...available, status_publish_error: 'push_failed'};
  await f.board.open();
  const table = f.dialog().query(n => n.tag === 'table');
  assert.match(table.textContent, /本机/);
  assert.doesNotMatch(table.textContent, /arm64|branch_protected|push_failed/);
  assert.match(table.textContent, /已同步/);
  assert.match(table.textContent, /状态暂未上报至远端，本机同步不受影响/);
  assert.match(f.dialog().textContent, /远端状态分支受保护，本机已同步/);
  f.control(UNSAFE).click();
  assert.match(f.dialog().textContent, /架构：arm64/);
  f.board.destroy();
});

test('catalogue hides empty types and only expands substantive descriptions', async () => {
  const f = await fixture();
  f.status.inventory = {skills: [
    {name: 'same', scope: 'company', summary: 'Generate tests', description: 'Generate tests.'},
    {name: 'prefix', scope: 'company', summary: 'Generate tests', description: 'Use this skill when the user wants to Generate tests.'},
    {name: 'long', scope: 'company', summary: 'Generate tests', description: 'Generate tests and verify edge cases in the project.'},
  ]};
  await f.board.open('assets');
  assert.equal(f.dialog().query(n => n.tag === 'button' && n.textContent === '全局规则 (0)'), undefined);
  assert.equal(f.dialog().query(n => n.tag === 'button' && n.textContent === '插件 (0)'), undefined);
  assert.ok(f.control('全部来源 (3)'));
  assert.ok(f.control('全部类型 (3)'));
  assert.equal(f.dialog().all(n => n.tag === 'button' && n.textContent === '展开完整说明').length, 1);
  const heading = f.dialog().query(n => n.className === 'cap-sync-catalogue-heading');
  assert.match(heading.textContent, /我的能力（3）.*新建 Skill/);
  f.board.destroy();
});

test('configured repositories and rescan collapse; empty configuration and probe preview open', async () => {
  const f = await fixture();
  f.status.config.repos.personal.url = '';
  await f.board.open('setup');
  const details = () => f.dialog().all(n => n.tag === 'details' && n.children[0]?.textContent === '修改仓库地址或检测权限');
  assert.equal(details()[0].getAttribute('open'), undefined);
  assert.equal(details()[1].getAttribute('open'), '');
  const rescan = () => f.dialog().query(n => n.tag === 'details' && n.children[0]?.textContent === '重新扫描本机能力与分仓');
  assert.equal(rescan().getAttribute('open'), undefined);
  const save = f.control('保存设置');
  assert.equal(save.className, 'cn-btn cn-btn-primary');
  assert.equal(save.parent.className, 'cap-sync-actions');
  await f.control('检测仓库权限').click();
  assert.equal(details()[0].getAttribute('open'), '');
  await f.control('扫描并预览分仓').click();
  assert.equal(rescan().getAttribute('open'), '');
  assert.doesNotMatch(f.dialog().textContent, /托管软链/);
  f.board.destroy();
  const fresh = await fixture();
  fresh.status.repos.company = {...available, files_synced: null};
  await fresh.board.open('setup');
  assert.equal(fresh.dialog().query(n => n.tag === 'details' && n.children[0]?.textContent === '重新扫描本机能力与分仓').getAttribute('open'), '');
  fresh.board.destroy();
});
