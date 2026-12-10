'use strict';

const assert = require('node:assert/strict');
const {test} = require('node:test');

const endpoint = '/api/teams/aiden-gemini';
const updateEvent = 'tatai:team-aiden-gemini-updated';

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.dataset = {};
    this.attributes = {};
    this.listeners = {};
    this.className = '';
    this.text = '';
  }

  get textContent() { return this.text + this.children.map(child => child.textContent).join(''); }
  set textContent(text) { this.text = text; this.replaceChildren(); }
  set innerHTML(value) { assert.fail('unexpected HTML assignment: ' + value); }
  get style() { assert.fail('unexpected inline style access'); }

  setAttribute(name, value) {
    assert.notEqual(name, 'style');
    this.attributes[name] = value;
  }

  addEventListener(name, listener) { this.listeners[name] = listener; }
  click() { if (!this.disabled) return this.listeners.click(); }
  append(...nodes) {
    for (const node of nodes) {
      if (node.parent) node.parent.children = node.parent.children.filter(child => child !== node);
      node.parent = this;
      this.children.push(node);
    }
  }

  replaceChildren(...nodes) {
    for (const child of this.children) child.parent = null;
    this.children = [];
    this.append(...nodes);
  }

  find(predicate) {
    if (predicate(this)) return this;
    return this.children.map(child => child.find(predicate)).find(Boolean);
  }
}

function reply(data, status = 200) {
  return {ok: status < 400, status, json: async () => data, text: async () => JSON.stringify(data)};
}

async function mountTabs(t, {enabled = false, available = true, reason, missing, isRelay = false, write} = {}) {
  const {createTeamsTab} = await import('../web/src/settings/teams-tab.js');
  const {createHostsTab} = await import('../web/src/settings/hosts-tab.js');
  const view = new EventTarget();
  view.CustomEvent = CustomEvent;
  const events = [];
  view.addEventListener(updateEvent, event => events.push(event.detail));
  const doc = {
    defaultView: view,
    createElement: tag => new Element(tag),
    createTextNode: text => Object.assign(new Element('text'), {text}),
  };
  const calls = [];
  const notifications = [];
  let status = {enabled, available, reason};
  let read = () => reply(status);
  if (missing === '404') read = () => reply({error: 'not found'}, 404);
  if (missing === 'unmocked') read = () => reply({});
  const transport = {name: isRelay ? 'relay' : 'local'};
  const request = async (path, init) => {
    const {method} = init;
    const body = init.body && JSON.parse(init.body);
    calls.push({path, method, body});
    if (path === endpoint) {
      if (method === 'GET') return read();
      if (write) return write(body);
      status = {...status, enabled: body.enabled};
      return reply({ok: true, ...status});
    }
    if (path === '/api/teams/catalog') return reply({
      presets: [{id: 'dev', name: '研发', mode: 'pipeline', roles: []}],
    });
    if (path === '/api/antigravity-transport') return reply({mode: 'app'});
    return reply({});
  };
  const common = {doc, onNotify: (...args) => notifications.push(args)};
  const teams = createTeamsTab({...common, net: {transport, request}});
  const hosts = createHostsTab({...common, net: {transport, request}, isRelay});
  const teamRoot = new Element('div');
  const hostRoot = new Element('div');
  t.after(() => {
    teams.destroy();
    hosts.destroy();
  });
  await Promise.all([teams.mount(teamRoot), hosts.mount(hostRoot)]);
  return {teams, hosts, teamRoot, hostRoot, calls, notifications, events, setRead: fn => { read = fn; }};
}

const section = (root, name) => root.find(node => node.dataset.section === name);
const card = root => section(root, 'team-aiden-gemini');
const button = (root, value) => card(root).find(node => node.dataset.aidenGemini === value);
const save = root => root.find(node => node.dataset.action === 'save-teams-catalog');
const pressed = (root, value) => button(root, value).attributes['aria-pressed'];

test('both settings tabs render the switch at their designated entry point', async t => {
  for (const isRelay of [false, true]) {
    const {teamRoot, hostRoot} = await mountTabs(t, {isRelay});
    assert.match(card(teamRoot).textContent, /编队 Gemini 路由（Aiden 网关）/);
    const presetStrip = teamRoot.find(node => node.className === 'tm-preset-bar');
    assert.equal(teamRoot.children.indexOf(card(teamRoot).parent) + 1, teamRoot.children.indexOf(presetStrip));
    assert.equal(hostRoot.children.indexOf(section(hostRoot, 'antigravity-transport')) + 1,
      hostRoot.children.indexOf(card(hostRoot).parent));
    assert.equal(pressed(hostRoot, 'off'), 'true');
  }
});

test('writes update both tabs, emit events, and preserve clean and dirty team forms', async t => {
  const {teamRoot, hostRoot, calls, events} = await mountTabs(t);
  const cleanSave = save(teamRoot);
  const enabling = button(teamRoot, 'on').click();
  assert.equal(pressed(hostRoot, 'on'), 'true');
  assert.equal(button(hostRoot, 'off').disabled, true);
  await enabling;
  assert.equal(save(teamRoot), cleanSave);
  assert.equal(cleanSave.textContent, '保存全部编队配置');

  teamRoot.find(node => node.dataset.action === 'add-blank-role').click();
  const dirtySave = save(teamRoot);
  assert.match(dirtySave.textContent, /\*$/);
  await button(hostRoot, 'off').click();
  assert.equal(pressed(teamRoot, 'off'), 'true');
  assert.equal(save(teamRoot), dirtySave);
  assert.deepEqual(calls.filter(call => call.method !== 'GET'), [
    {path: endpoint, method: 'POST', body: {enabled: true}},
    {path: endpoint, method: 'POST', body: {enabled: false}},
  ]);
  assert.deepEqual(events.map(event => event.enabled), [true, false]);
});

test('unavailable gateway explains why and still permits switching an enabled preference off', async t => {
  const reason = '未找到 Codex CLI';
  const {teamRoot, hostRoot, calls} = await mountTabs(t, {enabled: true, available: false, reason});
  assert.equal(button(teamRoot, 'on').disabled, true);
  assert.match(card(teamRoot).textContent, /本机未配置 Aiden/);
  assert.match(card(hostRoot).textContent, /未找到 Codex CLI/);
  assert.equal(button(hostRoot, 'off').disabled, false);
  await button(hostRoot, 'off').click();
  assert.equal(pressed(teamRoot, 'off'), 'true');
  assert.deepEqual(calls.find(call => call.method === 'POST').body, {enabled: false});
});

test('permission and network failures roll back both switches and display an error', async t => {
  for (const [write, expected] of [
    [() => reply({error: 'forbidden'}, 403), /当前设备无权修改全局设置，请在主机端修改或授权/],
    [() => { throw new Error('网络连接失败'); }, /网络连接失败/],
  ]) {
    const {teamRoot, hostRoot, notifications, events} = await mountTabs(t, {write, isRelay: true});
    await button(hostRoot, 'on').click();
    for (const root of [teamRoot, hostRoot]) {
      assert.equal(pressed(root, 'off'), 'true');
      assert.match(card(root).find(node => node.attributes.role === 'alert').textContent, expected);
    }
    assert.match(notifications[0][0], expected);
    assert.equal(events.length, 0);
  }
});

test('404 and unmocked responses hide both cards silently', async t => {
  for (const missing of ['404', 'unmocked']) {
    const {teams, hosts, teamRoot, hostRoot, notifications} = await mountTabs(t, {missing});
    await Promise.all([teams.refresh(), hosts.refresh()]);
    assert.equal(card(teamRoot), undefined);
    assert.equal(card(hostRoot), undefined);
    assert.doesNotMatch(teamRoot.textContent + hostRoot.textContent, /切换编队 Gemini 路由失败/);
    assert.deepEqual(notifications, []);
  }
});

test('stale reads and polling in the five-second settle window preserve a successful write', async t => {
  t.mock.timers.enable({apis: ['Date'], now: 10000});
  const {teams, hosts, teamRoot, hostRoot, setRead, calls} = await mountTabs(t);
  let completeRead;
  setRead(() => new Promise(resolve => { completeRead = resolve; }));
  const pending = teams.refresh();
  await button(hostRoot, 'on').click();
  completeRead(reply({enabled: false, available: true}));
  await pending;
  assert.equal(pressed(teamRoot, 'on'), 'true');
  setRead(() => reply({enabled: false, available: true}));
  const reads = () => calls.filter(call => call.path === endpoint && call.method === 'GET').length;
  const before = reads();
  t.mock.timers.tick(4999);
  await hosts.refresh();
  assert.equal(reads(), before);
  assert.equal(pressed(hostRoot, 'on'), 'true');
  t.mock.timers.tick(1);
  await hosts.refresh();
  assert.equal(pressed(teamRoot, 'off'), 'true');
});
