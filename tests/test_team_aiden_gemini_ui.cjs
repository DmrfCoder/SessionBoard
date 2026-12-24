'use strict';

const assert = require('node:assert/strict');
const {test} = require('node:test');

const endpoint = '/api/teams/aiden-gemini';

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

async function mountTabs(t, {isRelay = false} = {}) {
  const {createTeamsTab} = await import('../web/src/settings/teams-tab.js');
  const {createHostsTab} = await import('../web/src/settings/hosts-tab.js');
  const doc = {
    defaultView: new EventTarget(),
    createElement: tag => new Element(tag),
    createTextNode: text => Object.assign(new Element('text'), {text}),
  };
  const calls = [];
  const notifications = [];
  const transport = {name: isRelay ? 'relay' : 'local'};
  const request = async (path, init) => {
    calls.push({path, method: init.method});
    assert.notEqual(path, endpoint, 'removed global switch must never be requested');
    if (path === '/api/teams/catalog') return reply({
      presets: [{id: 'dev', name: '研发', mode: 'pipeline', roles: []}],
    });
    if (path === '/api/antigravity-transport') return reply({mode: 'app'});
    return reply({});
  };
  const common = {doc, onNotify: (...args) => notifications.push(args), net: {transport, request}};
  const teams = createTeamsTab(common);
  const hosts = createHostsTab({...common, isRelay});
  const teamRoot = new Element('div');
  const hostRoot = new Element('div');
  t.after(() => { teams.destroy(); hosts.destroy(); });
  await Promise.all([teams.mount(teamRoot), hosts.mount(hostRoot)]);
  return {teams, hosts, teamRoot, hostRoot, calls, notifications};
}

const card = root => root.find(node => node.dataset.section === 'team-aiden-gemini');
const save = root => root.find(node => node.dataset.action === 'save-teams-catalog');

function assertNoSwitch({teamRoot, hostRoot, calls}) {
  for (const root of [teamRoot, hostRoot]) {
    assert.equal(card(root), undefined);
    assert.doesNotMatch(root.textContent, /编队 Gemini 路由（Aiden 网关）/);
  }
  assert.equal(calls.some(call => call.path === endpoint), false);
}

test('local and relay settings omit the removed global switch on mount and refresh', async t => {
  for (const isRelay of [false, true]) {
    const state = await mountTabs(t, {isRelay});
    assertNoSwitch(state);
    await Promise.all([state.teams.refresh(), state.hosts.refresh()]);
    assertNoSwitch(state);
    assert.deepEqual(state.notifications, []);
    assert.ok(state.calls.some(call => call.path === '/api/teams/catalog'));
    assert.ok(state.calls.some(call => call.path === '/api/antigravity-transport'));
  }
});

test('host refresh preserves dirty team edits without resurrecting the switch', async t => {
  const state = await mountTabs(t);
  state.teamRoot.find(node => node.dataset.action === 'add-blank-role').click();
  const dirtySave = save(state.teamRoot);
  assert.match(dirtySave.textContent, /\*$/);
  await state.hosts.refresh();
  assert.equal(save(state.teamRoot), dirtySave);
  assertNoSwitch(state);
});

test('removed card module and API exports have no source references', async () => {
  const fs = require('node:fs');
  const path = require('node:path');
  const source = path.join(__dirname, '../web/src');
  assert.equal(fs.existsSync(path.join(source, 'settings/aiden-gemini-card.js')), false);
  function inspect(directory) {
    for (const entry of fs.readdirSync(directory, {withFileTypes: true})) {
      const file = path.join(directory, entry.name);
      if (entry.isDirectory()) inspect(file);
      else if (entry.name.endsWith('.js')) assert.doesNotMatch(fs.readFileSync(file, 'utf8'),
        /createTeamAidenGeminiSection|fetchTeamAidenGemini|(?:save|update)TeamAidenGemini|aiden-gemini-card|team-aiden-gemini|\/api\/teams\/aiden-gemini/);
    }
  }
  inspect(source);
  const api = await import('../web/src/settings/api.js');
  for (const name of ['fetchTeamAidenGemini', 'saveTeamAidenGemini', 'updateTeamAidenGemini']) {
    assert.equal(name in api, false);
  }
});
