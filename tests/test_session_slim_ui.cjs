'use strict';

const assert = require('node:assert/strict');
const {test} = require('node:test');
const vm = require('node:vm');
const {legacy} = require('./harness/frontend.cjs');

const turn = () => new Promise(setImmediate);
const teamPath = '/api/sessions/team-1/team';
const historyPath = '/api/sessions/history/team';
const role = {id: 'review', mention: 'review', name: 'Reviewer', host: 'codex', model: 'test-model', enabled: true};
const gate = {status: 'fuse_warning', round: 2, max_rejections: 3};
const slim = {
  enabled: true, slim: true, status: 'idle', phase_label: '终验', role_count: 1, roles: [role],
  revision_count: 2, hop_count: 4, budget_hop_count: 1, final_gate_state: gate,
};
const full = {
  enabled: true, status: 'idle', phase_label: '终验',
  revision_count: 2, hop_count: 4, budget_hop_count: 1,
  roles: [{...role, prompt: 'Check all constraints', effort: 'high', bound_worker_sid: 'worker-1'}],
  acceptance_items: [{item_key: 'a', text: '核对测试输出', status: 'passed'}],
  final_gate_state: {...gate, summary: '缺少回归证据', hard_issues: [{reason: '漏测断线恢复'}]},
  final_gate: {enabled: true}, research_route: {enabled: true},
  max_hops: 9, max_revisions: 3, max_role_cycles: 5, auto_resume_on_restart: false,
};
const teamTask = (team = slim, stamp = 'initial') => ({
  session_id: 'team-1', title: 'Team', status: 'completed', provider: 'codex', content_stamp: stamp, team,
});
const historyTask = {session_id: 'history', title: 'History', status: 'completed', provider: 'trae', has_team_resume_config: true};
const resumeConfig = {
  id: 'saved', name: '已保存配置', mode: 'dynamic', max_hops: 12,
  roles: full.roles.map(role => ({...role, session_policy: 'auto'})),
};

function node(tag = 'div') {
  const listeners = new Map();
  return {
    tagName: tag.toUpperCase(), children: [], dataset: {}, style: {}, attributes: {},
    hidden: false, textContent: '', className: '',
    classList: {add() {}, remove() {}, contains: () => false, toggle() {}},
    setAttribute(key, value) { this.attributes[key] = value; },
    addEventListener(type, handler) { listeners.set(type, handler); },
    click() { return listeners.get('click')?.({target: this}); },
    append(...children) { children.forEach(child => this.insertBefore(child, null)); },
    prepend(child) { this.insertBefore(child, this.children[0]); },
    replaceChildren(...children) { this.children = []; this.append(...children); },
    insertBefore(child, next) {
      child.parentElement = this;
      const at = this.children.indexOf(next);
      this.children.splice(at < 0 ? this.children.length : at, 0, child);
    },
    remove() {
      const siblings = this.parentElement.children;
      siblings.splice(siblings.indexOf(this), 1);
    },
  };
}

function find(root, predicate) {
  return predicate(root) ? root : root.children.map(child => find(child, predicate)).find(Boolean);
}

function reply(data, status = 200, etag = null) {
  return {status, ok: status === 200, headers: {get: (key) => key === 'etag' ? etag : null},
    text: async () => JSON.stringify(data)};
}

function detail(team = full, etag = '"team"') {
  return reply({ok: true, session_id: 'team-1', team, team_resume_config: null, has_team_resume_config: false}, 200, etag);
}

function fixture({abort = true} = {}) {
  const root = node();
  const nodes = new Map();
  function addNode(id) {
    const element = Object.assign(node(), {id});
    root.append(element);
    nodes.set(id, element);
    return element;
  }
  const $ = (id) => nodes.get(id) || find(root, element => element.id === id) || null;
  for (const id of [
    'detail-head', 'composer-area', 'detail-title', 'detail-id', 'detail-status', 'detail-usage', 'team-mode-btn',
    'conversation', 'composer-card', 'open-app', 'prompt', 'final-only', 'settings-panel', 'settings-toggle',
    'shell', 'total', 'running',
  ]) addNode(id);
  const requests = [];
  const errors = [];
  const lists = [];
  let latestList = [];
  const renderedLists = [];
  const storage = new Map();
  const localStorage = {setItem: (key, value) => storage.set(key, value), getItem: (key) => storage.get(key)};
  const ctx = vm.createContext({
    $,
    document: {body: root, createElement: node, createTextNode: text => Object.assign(node(), {textContent: text})},
    setTimeout, clearTimeout, AbortController: abort ? AbortController : undefined, localStorage,
    Option: function(text, value) { return Object.assign(node('option'), {textContent: text, value}); },
    tasks: [], selected: null, draft: null, serverMessages: [], messageNodes: new Map(),
    messages: addNode('messages'), selectionGeneration: 0, messagesAbort: null, listScrollFrame: 0,
    finalOnlyKey: 'final-', promptDrafts: {save() {}, load: () => ''}, conversationScroller: {reset() {}},
    computer: 'mac-a', epoch: 0, guest: false, refreshBusy: null, refreshAgain: false,
    isListVisible: () => false, cancelAnimationFrame() {}, clearPendingPhotos() {}, schedulePromptResize() {},
    matchMedia: () => ({matches: false}), providerName: host => host, hostIcon: () => node('span'),
    showCachedConversation() {}, prefetchConversations() {}, showSync() {}, renderQuestions() {},
    taskStatusLabel: task => task?.status, usageText: () => '', readJson: async response => JSON.parse(await response.text()),
    renderComposer(task) {
      ctx.renderTeamGateRulingBar(task);
      ctx.renderTeamMentionBar(task);
    },
    refreshMessages() {}, refreshFollowup() {}, refreshQuestions() {}, refreshConfirmation() {},
    renderList: () => renderedLists.push(ctx.tasks),
    currentActiveComputerId: () => ctx.computer, currentComputerEpoch: () => ctx.epoch,
    isCurrentComputerEpoch: epoch => epoch === ctx.epoch, isShareGuest: () => ctx.guest,
    Tatai: {toast: {show: (...args) => errors.push(args)}},
    fetchBoardJson: async path => {
      assert.match(path, /^\/api\/sessions(?:\?|$)/);
      latestList = lists.shift() || latestList;
      return {sessions: structuredClone(latestList)};
    },
    fetch: (path, options) => {
      if (path === '/api/teams/catalog') return Promise.resolve(reply({presets: [], roles: []}));
      return new Promise(resolve => requests.push({path, options, resolve}));
    },
  });
  vm.runInContext(legacy('message-cache.js', 'teams.js', 'task-view.js', 'navigation.js', 'refresh.js'), ctx);
  const list = async (...tasks) => {
    lists.push(tasks);
    await ctx.refreshOnce();
    assert.equal(lists.length, 0);
  };
  const nextList = (...tasks) => lists.push(tasks);
  return {ctx, $, root, requests, errors, renderedLists, localStorage, list, nextList};
}

test('the slim list stays lightweight and selecting a team hydrates the rendered acceptance, roster and gate', async () => {
  const {ctx, requests, $, renderedLists, list} = fixture();
  await list(teamTask(), historyTask);
  assert.equal(requests.length, 0);
  assert.equal(renderedLists.at(-1)[0].team.roles[0].prompt, undefined);
  ctx.select('team-1');
  assert.equal(requests[0].path, teamPath);
  assert.equal($('team-mode-btn').textContent, '协同编队 (1)');
  assert.ok(find($('team-acceptance-bar'), item => item.textContent === '同步中…'));
  requests.shift().resolve(detail());
  await turn();
  assert.equal(ctx.tasks[0].team.slim, false);
  $('team-acceptance-bar')._acceptanceToggle.click();
  assert.ok(find($('team-acceptance-bar'), item => item.textContent === '核对测试输出'));
  assert.match(find($('team-mention-menu'), item => item.className === 'team-mention-item').title, /Check all constraints/);
  assert.ok(find($('team-gate-ruling-bar'), item => item.textContent.includes('缺少回归证据')));
  assert.ok(find($('team-gate-ruling-bar'), item => item.textContent.includes('漏测断线恢复')));
});

test('legacy list and guest selection retain full details when the team route is unavailable', async () => {
  const {ctx, requests, errors, $, list} = fixture();
  await list(teamTask(full));
  ctx.select('team-1');
  requests.shift().resolve(reply({}, 404));
  await turn();
  assert.equal(ctx.tasks[0].team.roles[0].prompt, full.roles[0].prompt);
  $('team-acceptance-bar')._acceptanceToggle.click();
  assert.ok(find($('team-acceptance-bar'), item => item.textContent === '核对测试输出'));
  assert.deepEqual(errors, []);
  await list(teamTask({...full, phase_label: '旧后端的新状态'}, 'legacy-update'));
  assert.equal(requests.length, 0);
  ctx.guest = true;
  ctx.select('team-1');
  assert.equal(requests.length, 0);
});

test('a slim refresh keeps newer runtime while loading and accepts the server-confirmed ETag', async () => {
  const {ctx, requests, list} = fixture();
  await list(teamTask());
  ctx.select('team-1');
  requests.shift().resolve(detail());
  await turn();
  const current = {
    ...slim, status: 'running', phase_label: '实现', active_role_id: 'review', active_role_name: 'Reviewer',
    active_role_host: 'codex', active_worker_sid: 'new-worker', active_roles: [{role_id: 'review'}],
    checkpoint: {status: 'ready'}, last_error: '最新状态', revision_count: 3, hop_count: 5, budget_hop_count: 2,
    final_gate_state: {status: 'accepted', round: 3},
  };
  await list(teamTask(current, 'later'));
  assert.equal(ctx.tasks[0].team.slim, true);
  for (const [key, value] of Object.entries(current)) {
    if (key === 'roles') continue;
    assert.deepEqual(ctx.tasks[0].team[key], value);
  }
  for (const key of ['acceptance_items', 'final_gate', 'research_route', 'max_hops', 'max_revisions', 'max_role_cycles', 'auto_resume_on_restart']) {
    assert.deepEqual(ctx.tasks[0].team[key], full[key]);
  }
  assert.equal(ctx.tasks[0].team.roles[0].prompt, full.roles[0].prompt);
  assert.equal(requests[0].options.headers['If-None-Match'], '"team"');
  requests.shift().resolve(reply(null, 304));
  await turn();
  assert.equal(ctx.tasks[0].team.status, full.status);
  assert.deepEqual(ctx.tasks[0].team.final_gate_state, full.final_gate_state);
  assert.equal(ctx.tasks[0].team.slim, false);
  await list(teamTask(current, 'later'));
  const {slim: ignored, role_count: count, roles, ...runtime} = current;
  requests.shift().resolve(detail({...full, ...runtime, roles: full.roles}));
  await turn();
  assert.equal(ctx.tasks[0].team.slim, false);
  await list(teamTask(current, 'later'));
  assert.equal(requests.length, 0);
  await list(teamTask(current, 'content-only-change'));
  requests.shift().resolve(reply(null, 304));
  await turn();
  assert.equal(ctx.tasks[0].team.slim, false);
});

test('the editor adopts newer full details from both a stale list and a cold-start snapshot', async () => {
  const advanced = {
    ...full, preset_id: 'live-preset', coordinator_role: 'review',
    status: 'running', phase_label: '下一阶段', hop_count: 8,
  };
  for (const fromSnapshot of [false, true]) {
    const {ctx, requests, root, localStorage, errors, list} = fixture();
    if (fromSnapshot) {
      const snapshot = ctx.createBoardSnapshotCache(localStorage);
      snapshot.save('mac-a', {tasks: [teamTask(advanced)], selected: 'team-1'});
      ctx.tasks = snapshot.load('mac-a').tasks;
      assert.equal(ctx.tasks[0].team.preset_id, undefined);
      assert.equal(ctx.tasks[0].team.coordinator_role, undefined);
      assert.equal(ctx.tasks[0].team.hop_count, undefined);
    } else {
      await list(teamTask());
      assert.equal(ctx.tasks[0].team.hop_count, 4);
    }
    ctx.select('team-1');
    const opening = ctx.openSessionTeamModal('team-1');
    assert.equal(requests.length, 1);
    requests.shift().resolve(detail(advanced));
    await opening;
    assert.deepEqual({...ctx.tasks[0].team}, {...advanced, slim: false});
    assert.ok(find(root, item => item.textContent === '保存编队变更'));
    assert.deepEqual(errors, []);
  }
});

test('a force read retries after an in-flight list update and preserves the pending gate ruling', async () => {
  const {ctx, requests, root, list, errors} = fixture();
  await list(teamTask());
  ctx.selected = 'team-1';
  ctx.showTask();
  const opening = ctx.openSessionTeamModal('team-1');
  const oldDetail = requests.shift();
  const ruling = find(root, item => item.dataset.gateAction === 'accept').click();
  const rulingPost = requests.shift();
  assert.equal(JSON.parse(rulingPost.options.body).action, 'gate_accept');

  const updated = {...slim, phase_label: '新列表状态', hop_count: 7};
  await list(teamTask(updated, 'new-list'));
  oldDetail.resolve(detail());
  await turn();
  assert.equal(ctx.tasks[0].team.hop_count, 7);
  assert.equal(ctx.tasks[0].team.phase_label, updated.phase_label);
  assert.equal(ctx.tasks[0].team.final_gate_state.status, 'accepted');
  assert.equal(requests.length, 1);
  const refreshed = {...full, phase_label: updated.phase_label, hop_count: 7};
  requests.shift().resolve(detail(refreshed, '"new-team"'));
  await opening;
  assert.equal(ctx.tasks[0].team.slim, false);
  assert.equal(ctx.tasks[0].team.roles[0].prompt, full.roles[0].prompt);
  assert.equal(ctx.tasks[0].team.final_gate_state.status, 'accepted');
  assert.ok(find(root, item => item.textContent === '保存编队变更'));
  assert.deepEqual(errors, []);
  assert.deepEqual(requests, []);

  rulingPost.resolve(reply({error: '裁决未保存'}, 409));
  await ruling;
  assert.equal(ctx.tasks[0].team.final_gate_state.status, 'fuse_warning');
  assert.equal(ctx.tasks[0].team.hop_count, 7);
  assert.equal(ctx.tasks[0].team.slim, false);
});

test('an editing read preserves a second in-flight list change and does not retry again', async () => {
  const {ctx, requests, root, list, errors} = fixture();
  await list(teamTask());
  ctx.selected = 'team-1';
  const opening = ctx.openSessionTeamModal('team-1');
  for (const [hop, stamp] of [[5, 'second'], [6, 'third']]) {
    assert.equal(requests.length, 1);
    const request = requests.shift();
    await list(teamTask({...slim, hop_count: hop}, stamp));
    request.resolve(detail({...full, hop_count: hop - 1}));
    await turn();
    assert.equal(ctx.tasks[0].team.hop_count, hop);
  }
  await opening;
  assert.equal(requests.length, 0);
  assert.equal(find(root, item => item.className === 'team-modal-backdrop'), undefined);
  assert.match(errors.at(-1)[0], /无法加载完整的编队配置/);
});

test('editing waits for full data, deduplicates clicks and preserves prompts on save', async () => {
  const {ctx, requests, root, list} = fixture();
  await list(teamTask());
  ctx.select('team-1');
  const opening = ctx.openSessionTeamModal('team-1');
  await ctx.openSessionTeamModal('team-1');
  assert.equal(requests.length, 1);
  assert.equal(find(root, item => item.className === 'team-modal-backdrop'), undefined);
  requests.shift().resolve(detail());
  await opening;
  const button = find(root, item => item.textContent === '保存编队变更');
  assert.ok(button);
  const saving = button.click();
  const post = requests.shift();
  assert.equal(post.path, teamPath);
  const body = JSON.parse(post.options.body);
  assert.equal(body.action, 'update');
  assert.equal(body.team.roles[0].prompt, full.roles[0].prompt);
  assert.equal(body.team.roles[0].effort, 'high');
  const updated = {...full, roles: [{...full.roles[0], prompt: 'Saved prompt'}]};
  post.resolve(reply({ok: true, team: updated}));
  await saving;
  await list(teamTask());
  assert.equal(ctx.tasks[0].team.roles[0].prompt, 'Saved prompt');
});

test('failed detail requests block editing and restarting before any POST', async () => {
  const {ctx, requests, root, errors, list} = fixture();
  await list(teamTask(), historyTask);
  for (const [sid, status, message] of [
    ['team-1', 403, /无法加载完整的编队配置/],
    ['history', 404, /无法加载上次的编队配置/],
  ]) {
    const opening = ctx.openSessionTeamModal(sid);
    requests.shift().resolve(reply({}, status));
    await opening;
    assert.equal(find(root, item => item.className === 'team-modal-backdrop'), undefined);
    assert.match(errors.at(-1)[0], message);
  }
  assert.equal(requests.length, 0);
});

test('historical team details populate the restart editor and survive list refresh and snapshotting', async () => {
  const {ctx, requests, root, $, localStorage, list} = fixture();
  await list(historyTask);
  ctx.select('history');
  assert.equal($('team-mode-btn').textContent, '重新开启多 Agent');
  assert.equal($('team-mode-btn').hidden, false);
  assert.equal(requests.length, 0);
  const opening = ctx.openSessionTeamModal('history');
  const request = requests.shift();
  assert.equal(request.path, historyPath);
  request.resolve(reply({
    ok: true, session_id: 'history', team: null, team_resume_config: resumeConfig, has_team_resume_config: true,
  }));
  await opening;
  await list(historyTask, teamTask(full));
  assert.deepEqual(ctx.tasks[0].team_resume_config, resumeConfig);
  const snapshot = ctx.createBoardSnapshotCache(localStorage);
  snapshot.save('mac-a', {tasks: Object.values(ctx.tasks), selected: 'history'});
  const saved = snapshot.load('mac-a').tasks;
  assert.equal(saved[0].has_team_resume_config, true);
  assert.equal(saved[0].team_resume_config, undefined);
  assert.equal(saved[1].team.slim, true);
  assert.equal(saved[1].team.roles[0].prompt, undefined);
  const saving = find(root, item => item.textContent === '立即开启多 Agent 协作').click();
  const post = requests.shift();
  const body = JSON.parse(post.options.body);
  assert.equal(body.action, 'enable');
  assert.deepEqual(body.team, resumeConfig);
  post.resolve(reply({ok: true, team: full}));
  await saving;
});

test('late responses after changing selections or computers are discarded, even without AbortController', async () => {
  const {ctx, requests, root, list} = fixture({abort: false});
  await list(teamTask(), historyTask);
  ctx.select('team-1');
  const obsolete = requests.shift();
  const opening = ctx.openSessionTeamModal('team-1');
  ctx.select('history');
  ctx.select('team-1');
  const oldComputer = requests.shift();
  obsolete.resolve(detail());
  await opening;
  assert.equal(ctx.tasks[0].team.slim, true);
  assert.equal(find(root, item => item.className === 'team-modal-backdrop'), undefined);

  ctx.computer = 'mac-b';
  ctx.epoch++;
  ctx.tasks = [teamTask()];
  oldComputer.resolve(detail());
  await turn();
  assert.equal(ctx.tasks[0].team.slim, true);
  ctx.select('team-1');
  const newComputer = requests.shift();
  assert.equal(newComputer.options.headers, undefined);
  const newRole = {...full.roles[0], prompt: 'Mac B prompt'};
  newComputer.resolve(detail({...full, roles: [newRole]}));
  await turn();
  assert.equal(ctx.tasks[0].team.roles[0].prompt, 'Mac B prompt');
  ctx.computer = 'mac-a';
  ctx.epoch++;
  ctx.tasks = [teamTask()];
  ctx.hydrateTasksWithTeamDetails(ctx.tasks);
  assert.equal(ctx.tasks[0].team.roles[0].prompt, undefined);
});

test('goal changes update the selected session immediately and disabling the team refreshes its cache', async () => {
  const {ctx, requests, root, list, nextList} = fixture();
  await list(teamTask());
  ctx.select('team-1');
  requests.shift().resolve(detail());
  await turn();

  const newItem = {item_key: 'b', kind: 'north_star', text: '新增的总目标', status: 'pending'};
  const action = ctx.submitTeamAcceptance(ctx.tasks[0], {}, {action: 'add', kind: newItem.kind, text: newItem.text});
  const acceptancePost = requests.shift();
  assert.equal(acceptancePost.path, '/api/sessions/team-1/goals');
  assert.deepEqual(JSON.parse(acceptancePost.options.body), {action: 'add', kind: 'north_star', text: newItem.text});
  const goalLedger = {epoch: 1, ledger_version: 2, items: [newItem]};
  acceptancePost.resolve(reply({ok: true, team: full, goal_ledger: goalLedger}));
  await action;
  assert.deepEqual(ctx.tasks[0].goal_ledger, goalLedger);

  await ctx.openSessionTeamModal('team-1');
  const disabling = find(root, item => item.textContent === '退出多 Agent 模式').click();
  const disablePost = requests.shift();
  assert.equal(JSON.parse(disablePost.options.body).action, 'disable');
  const disabledTask = {...historyTask, session_id: 'team-1'};
  nextList(disabledTask);
  disablePost.resolve(reply({ok: true, team: null}));
  await disabling;
  const saved = vm.runInContext('sessionTeamDetailCache.get(sessionTeamDetailKey("team-1"))', ctx);
  assert.equal(saved.team, null);
  assert.equal(saved.has_team_resume_config, true);
  await list(disabledTask);
  assert.equal(ctx.tasks[0].team, undefined);
  assert.equal(ctx.tasks[0].has_team_resume_config, true);
});

test('the bounded cache evicts its least recently used entry and does not mark a changed roster as complete', async () => {
  const {ctx, list} = fixture();
  for (let index = 0; index < 32; index++) ctx.cacheSessionTeamMutation('s' + index, {team: full});
  const keep = {...teamTask(slim, null), session_id: 's0'};
  ctx.hydrateTasksWithTeamDetails([keep]);
  ctx.cacheSessionTeamMutation('s32', {team: full});
  assert.equal(vm.runInContext('sessionTeamDetailCache.size', ctx), 32);
  await list({...teamTask(slim, null), session_id: 's1'}, {...teamTask(slim, null), session_id: 's0'});
  assert.equal(ctx.tasks[0].team.slim, true);
  assert.equal(ctx.tasks[0].team.roles[0].prompt, undefined);
  assert.equal(ctx.tasks[1].team.slim, false);

  const changedRoster = {...slim, roles: [{...role, id: 'new-reviewer'}]};
  await list({...teamTask(changedRoster, null), session_id: 's0'});
  assert.equal(ctx.tasks[0].team.slim, true);
  assert.equal(ctx.tasks[0].team.roles[0].id, 'new-reviewer');
  assert.equal(ctx.tasks[0].team.roles[0].prompt, undefined);
});
