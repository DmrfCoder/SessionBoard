import assert from 'node:assert/strict';
import {test} from 'node:test';
import vm from 'node:vm';
import {createConcurrencySection} from '../web/src/settings/concurrency-card.js';
import {createTeamsTab} from '../web/src/settings/teams-tab.js';
import frontend from './harness/frontend.cjs';
class Element {
  constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.dataset = {}; this.listeners = {}; this.attributes = {}; this.style = {}; this.text = ''; }
  get textContent() { return this.text + this.children.map(c => c.textContent).join(''); }
  set textContent(v) { this.text = v; this.replaceChildren(); }
  set innerHTML(v) { assert.fail('inline HTML'); }
  setAttribute(k, v) { assert.notEqual(k, 'style'); this.attributes[k] = v; }
  addEventListener(k, f) { (this.listeners[k] ||= []).push(f); }
  fire(k) { for (const f of this.listeners[k] || []) f({target: this}); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  find(f) { return f(this) ? this : this.children.map(c => c.find(f)).find(Boolean); }
}
async function mount(t, channels, company = false, roleOverrides = {}) {
  // Discovery must run even if the main application has already cached models.
  globalThis.modelCatalog = [{id: 'cached-model'}];
  const role = {id: 'lead', mention: 'lead', name: '主控', host: 'codex', model: '', codex_profile: 'custom-old', model_provider: 'custom-provider', ...roleOverrides};
  const original = {id: 'dev', name: '研发', mode: 'pipeline', roles: [role]};
  if (company) original.channel_policy = {mode: 'company_only', on_unavailable: 'pause', allowed_profiles: ['ark-coding-plan'], allowed_providers: ['aiden_gw']};
  const saved = [], calls = [];
  const reply = data => ({ok: true, json: async () => data, text: async () => JSON.stringify(data)});
  const net = {request: async (url, opts) => {
    calls.push(url);
    if (url === '/api/models') return reply({models: [], codex_channels: channels});
    if (url === '/api/teams/catalog') {
      if (opts.method === 'PUT') { const body = JSON.parse(opts.body); saved.push(body); return reply(body); }
      return reply({presets: [original], roles: []});
    }
    return reply({});
  }};
  const doc = {createElement: tag => new Element(tag), createTextNode: text => Object.assign(new Element('text'), {text})};
  const root = new Element('div');
  const tab = createTeamsTab({net, doc});
  t.after(() => { tab.destroy(); delete globalThis.modelCatalog; });
  await tab.mount(root);
  const field = (key) => root.find(n => n.dataset.teamField === key);
  const roleField = key => root.find(n => n.dataset.roleField === key);
  const save = async () => { await root.find(n => n.dataset.action === 'save-teams-catalog').listeners.click[0](); return saved.at(-1); };
  return {root, field, roleField, save, calls, original};
}
test('discovered channels, custom names, empty models and clone retain independent policy', async t => {
  const {root, field, roleField, save, calls, original} = await mount(t, {profiles: [{id: 'ark-coding-plan'}], providers: [{id: 'aiden_gw'}]}, true);
  assert.ok(calls.includes('/api/models'));
  assert.ok(root.find(n => n.tagName === 'OPTION' && n.value === 'ark-coding-plan'));
  root.find(n => n.dataset.action === 'clone-team-preset').fire('click');
  field('allowed_profiles').value = 'future, future，ark-coding-plan'; field('allowed_profiles').fire('input');
  roleField('codex_profile').value = 'future'; roleField('codex_profile').fire('input');
  roleField('model_provider').value = 'custom-new'; roleField('model_provider').fire('input');
  const data = await save();
  assert.deepEqual(data.presets[0].channel_policy.allowed_profiles, ['ark-coding-plan']);
  assert.deepEqual(data.presets[1].channel_policy.allowed_profiles, ['future', 'ark-coding-plan']);
  assert.equal(data.presets[1].roles[0].codex_profile, 'future');
  assert.equal(data.presets[1].roles[0].model_provider, 'custom-new');
  assert.equal(data.presets[1].roles[0].model, '');
  assert.equal(original.roles[0].codex_profile, 'custom-old');
});
test('old backend stays unlocked; enable, candidate selection, disable and host change work', async t => {
  const {root, field, roleField, save} = await mount(t, undefined);
  assert.equal(field('company_only').checked, false);
  assert.equal((await save()).presets[0].channel_policy, undefined);
  field('company_only').checked = true; field('company_only').fire('change');
  assert.ok(field('allowed_providers'));
  field('allowed_providers').value = 'aiden_gw'; field('allowed_providers').fire('input');
  assert.equal((await save()).presets[0].channel_policy.on_unavailable, 'pause');
  field('company_only').checked = false; field('company_only').fire('change');
  const host = root.find(n => n.tagName === 'SELECT' && n.children.some(c => c.value === 'claude'));
  host.value = 'claude'; host.fire('change');
  assert.equal(roleField('codex_profile'), undefined);
  const data = await save();
  assert.equal(data.presets[0].channel_policy, undefined);
  assert.equal(data.presets[0].roles[0].codex_profile, undefined);
  assert.equal(data.presets[0].roles[0].model_provider, undefined);
});
test('discovered allowlist candidate adds once without losing typed values', async t => {
  const {root, field, save} = await mount(t, {profiles: [{id: 'future'}], providers: []}, true);
  const candidate = root.find(n => n.dataset.channelCandidate === 'allowed_profiles');
  candidate.fire('click'); candidate.fire('click');
  assert.equal(field('allowed_profiles').value, 'ark-coding-plan, future');
  assert.deepEqual((await save()).presets[0].channel_policy.allowed_profiles, ['ark-coding-plan', 'future']);
});

test('company pause shows recovery status and only retries the same channel', () => {
  const checkpoint = {
    kind: 'company_channel',
    checkpoint_id: 'company-pause',
    blocked_role_mention: '3-1',
    can_fallback_cli: true,
    auto_resume_until: Date.now() / 1000 + 60,
  };
  const task = {
    session_id: 'team-1',
    team: {enabled: true, status: 'paused_checkpoint', checkpoint},
  };
  const scope = vm.createContext({
    document: {createElement: tag => new Element(tag)},
    tasks: [task],
  });
  vm.runInContext(frontend.legacy('teams.js'), scope);
  const calls = [];
  scope.runTeamAction = (sessionId, body, ui) => calls.push({sessionId, body, label: ui.label});
  const event = {
    text: '请连接桌面端后重试',
    team_meta: {...checkpoint, kind: 'checkpoint', checkpoint_kind: checkpoint.kind},
  };
  const card = scope.renderTeamEventCard(event, task.session_id);
  const title = '公司渠道暂不可用 · 已暂停等待恢复';
  assert.equal(card.find(n => n.className === 'team-checkpoint-title').textContent, title);
  assert.doesNotMatch(card.textContent, /桌面端|命令行/);
  assert.equal(scope.teamStateSummaryText(task), `${title}。渠道恢复后可点击上方「重试继续」。`);
  const flow = scope.buildTeamFlowModel(task, [event]);
  assert.equal(flow.headline, title);
  assert.equal(flow.nodes.find(node => node.state === 'paused').subtext, title);

  const actions = card.find(n => n.className === 'team-checkpoint-actions');
  assert.deepEqual(actions.children.map(n => n.textContent), ['重试继续']);
  actions.children[0].fire('click');
  assert.equal(calls.length, 1);
  assert.equal(calls[0].sessionId, task.session_id);
  assert.equal(calls[0].body.action, 'continue_checkpoint');
  assert.equal(calls[0].body.checkpoint_id, checkpoint.checkpoint_id);
  assert.equal(calls[0].body.harness_override, undefined);
  assert.equal(calls[0].label, '继续执行中…');

  const historical = scope.renderTeamEventCard({
    ...event, team_meta: {...event.team_meta, checkpoint_id: 'older-pause'},
  }, task.session_id);
  assert.equal(historical.find(n => n.className === 'team-checkpoint-actions').children.length, 0);
});

for (const pauseTitle of ['请求体或上下文超限 · 已暂停', '安全策略拦截 · 已暂停']) {
  test(`company pause renders backend title and hint: ${pauseTitle}`, () => {
    const hint = '请精简本步输入后，点击「重试继续」或发送新指令。';
    const checkpoint = {kind: 'company_channel', checkpoint_id: 'custom', pause_title: ` ${pauseTitle} `,
      resume_hint: ` ${hint} `, can_fallback_cli: true, reason: '详细原因'};
    const task = {session_id: 'team-custom', team: {enabled: true, status: 'paused_checkpoint', checkpoint}};
    const scope = vm.createContext({document: {createElement: tag => new Element(tag)}, tasks: [task]});
    vm.runInContext(frontend.legacy('teams.js'), scope);
    const event = {team_meta: {...checkpoint, kind: 'checkpoint', checkpoint_kind: 'company_channel'}};
    const card = scope.renderTeamEventCard(event, task.session_id);
    assert.equal(card.find(n => n.className === 'team-checkpoint-title').textContent, pauseTitle);
    assert.ok(card.textContent.includes(hint));
    assert.equal(scope.teamStateSummaryText(task), `${pauseTitle}。${hint}`);
    const flow = scope.buildTeamFlowModel(task, [event]);
    assert.equal(flow.headline, pauseTitle);
    const node = flow.nodes.find(n => n.state === 'paused');
    assert.equal(node.subtext, pauseTitle);
    assert.ok(node.title.includes(hint));
    assert.deepEqual(card.find(n => n.className === 'team-checkpoint-actions').children.map(n => n.textContent), ['重试继续']);
    assert.doesNotMatch(card.textContent, /公司渠道暂不可用|切换 CLI|个人账号/);
    assert.equal(scope.companyPauseTitle({pause_title: '   '}), '公司渠道暂不可用 · 已暂停等待恢复');
    assert.equal(scope.companyPauseResumeHint({resume_hint: '   '}), '渠道恢复后可点击上方「重试继续」。');
  });
}

test('company fallback channels add, edit, preserve and delete without dirty empty fields', async t => {
  const {root, save} = await mount(t, {profiles: [{id: 'ark-connector'}], providers: [{id: 'aiden_gw'}]}, true);
  const section = () => root.find(n => n.dataset.section === 'role-fallback-channels');
  const action = key => section().find(n => n.dataset.action === key);
  assert.match(section().textContent, /当前不兜底/);
  action('add-fallback-channel').fire('click');
  const set = (key, value) => { const input = section().find(n => n.dataset.roleField === key || n.dataset.fallbackField === key); input.value = value; input.fire(input.tagName === 'SELECT' ? 'change' : 'input'); };
  set('codex_profile', 'ark-connector'); set('model_provider', 'custom-company'); set('model', 'gpt-6.2-sol'); set('effort', 'medium');
  assert.deepEqual((await save()).presets[0].roles[0].fallback_channels, [{codex_profile: 'ark-connector', model_provider: 'custom-company', model: 'gpt-6.2-sol', effort: 'medium'}]);
  for (let i = 0; i < 5; i++) action('add-fallback-channel').fire('click');
  assert.equal((await save()).presets[0].roles[0].fallback_channels.length, 4);
  assert.equal(action('add-fallback-channel').disabled, true);
  for (let i = 0; i < 4; i++) action('delete-fallback-channel').fire('click');
  assert.equal((await save()).presets[0].roles[0].fallback_channels, undefined);
  action('add-fallback-channel').fire('click');
  const host = root.find(n => n.tagName === 'SELECT' && n.children.some(c => c.value === 'claude'));
  host.value = 'claude'; host.fire('change');
  assert.equal(section(), undefined);
  assert.equal((await save()).presets[0].roles[0].fallback_channels, undefined);
});

test('ordinary team hides fallback editor', async t => {
  const {root} = await mount(t, undefined);
  assert.equal(root.find(n => n.dataset.section === 'role-fallback-channels'), undefined);
});

test('manual-only role switch saves true, renders badge and removes the key when disabled', async t => {
  const {root, roleField, save, original} = await mount(t, undefined);
  const badge = () => root.find(n => n.dataset.roleBadge === 'manual_only');
  assert.equal(roleField('manual_only').checked, false);
  assert.equal(Object.hasOwn((await save()).presets[0].roles[0], 'manual_only'), false);
  assert.equal(badge(), undefined);
  assert.match(root.textContent, /仅手动 @ 触发（平时不自动调度，主控与后台审查不可委派）/);
  roleField('manual_only').checked = true;
  roleField('manual_only').fire('change');
  assert.equal(roleField('manual_only').checked, true);
  assert.equal((await save()).presets[0].roles[0].manual_only, true);
  assert.equal(badge().textContent, '仅手动 @');
  assert.equal(original.roles[0].manual_only, undefined);
  roleField('manual_only').checked = false;
  roleField('manual_only').fire('change');
  assert.equal(roleField('manual_only').checked, false);
  assert.equal(Object.hasOwn((await save()).presets[0].roles[0], 'manual_only'), false);
  assert.equal(badge(), undefined);
});

test('manual-only role loaded in settings starts checked with a badge', async t => {
  const {root, roleField, save} = await mount(t, undefined, false, {manual_only: true});
  assert.equal(roleField('manual_only').checked, true);
  assert.equal(root.find(n => n.dataset.roleBadge === 'manual_only').textContent, '仅手动 @');
  assert.equal((await save()).presets[0].roles[0].manual_only, true);
});

test('mergeSessionTeamDetail propagates and clears manual_only without stale flags', () => {
  const scope = vm.createContext({document: {createElement: tag => new Element(tag)}, tasks: []});
  vm.runInContext(frontend.legacy('teams.js'), scope);
  const role = {id: 'deepseek', mention: 'deepseek', name: '公司合规模型'};
  const merge = (task, listRole, fullRole) => {
    task.team.roles = [listRole];
    task.team.slim = true;
    scope.mergeSessionTeamDetail(task, {
      stamp: {content: 'v1'},
      team: {enabled: true, slim: false, roles: [{...fullRole, prompt: 'p'}]},
    });
    return task.team.roles[0];
  };
  const task = {content_stamp: 'v1', team: {enabled: true, slim: true, roles: [role]}};
  assert.equal(merge(task, {...role, manual_only: true}, role).manual_only, true);
  assert.equal(Object.hasOwn(merge(task, role, {...role, manual_only: true}), 'manual_only'), false);
  assert.equal(Object.hasOwn(merge(task, {...role, manual_only: false}, {...role, manual_only: true}), 'manual_only'), false);
  assert.equal(Object.hasOwn(merge(task, role, role), 'manual_only'), false);
  assert.equal(Object.hasOwn(merge(task, role, {...role, manual_only: false}), 'manual_only'), false);
});

test('mention bar keeps manual-only roles visible with a badge and explanation', () => {
  const bar = new Element('div');
  const scope = vm.createContext({
    document: {createElement: tag => new Element(tag), createTextNode: text => Object.assign(new Element('text'), {text})},
    tasks: [],
    $: id => id === 'team-mention-menu' ? bar : id === 'composer-card' ? new Element('div') : null,
  });
  vm.runInContext(frontend.legacy('teams.js'), scope);
  const role = {id: 'deepseek', mention: 'deepseek', name: '公司合规模型', manual_only: true};
  scope.renderTeamMentionBar({team: {enabled: true, mode: 'dynamic', roles: [role]}});
  const chip = bar.find(n => n.className === 'team-mention-item');
  assert.ok(chip);
  assert.equal(chip.find(n => n.dataset.manualOnly === 'true').textContent, '手动@');
  assert.match(chip.title, /\n仅限用户手动 @ 触发，平时不会自动调度/);
  scope.renderTeamMentionBar({team: {enabled: true, mode: 'dynamic', roles: [{...role, manual_only: false}]}});
  assert.equal(bar.find(n => n.dataset.manualOnly === 'true'), undefined);
  assert.doesNotMatch(bar.find(n => n.className === 'team-mention-item').title, /仅限用户手动/);
});

test('fallback ledger and overflow retry render safe compact summaries', () => {
  const scope = vm.createContext({document: {createElement: tag => new Element(tag)}, tasks: []});
  vm.runInContext(frontend.legacy('teams.js'), scope);
  const card = scope.renderTeamEventCard({text: '额度耗尽', team_meta: {kind: 'company_channel_fallback', from_model: 'aiden/sol', to_model: 'ark/sol', reset_at: 1798168140}}, 's');
  assert.equal(card.dataset.noticeKind, 'company_channel_fallback');
  assert.match(card.textContent, /公司渠道自动降级.*aiden\/sol → ark\/sol.*预计回切/);
  const retry = scope.renderTeamEventCard({team_meta: {kind: 'payload_overflow_fresh_retry'}}, 's');
  assert.match(retry.textContent, /同渠道换新重试/);
});


test('concurrency card separates host caps, presets and provider pool status', async () => {
  const doc = {createElement: tag => new Element(tag), createTextNode: text => Object.assign(new Element('text'), {text})};
  const data = {max_limit: 32, max_limit_antigravity: 24, max_codex_bridges: 24, max_antigravity_turns: 12,
    active_codex: 3, effective_codex_total: 24, resource: {},
    provider_pools: {aiden: {active: 2, effective_limit: 24}, ark: {active: 1, effective_limit: 24, rate_limited: true}, official: {active: 0, limit: 24}}};
  const net = {request: async () => ({ok: true, json: async () => data, text: async () => JSON.stringify(data)})};
  const section = createConcurrencySection({net, doc});
  await section.mount();
  const root = section.element;
  assert.equal(root.find(n => n.attributes['aria-label'] === 'Codex 最大并发上限').attributes.max, '32');
  assert.equal(root.find(n => n.attributes['aria-label'] === 'Antigravity 最大并发上限').attributes.max, '24');
  assert.match(root.textContent, /Aiden 2\/24 · Ark 1\/24（限流退避）/);
  assert.match(root.textContent, /按容量自动预留/);
  assert.match(root.textContent, /CPU 负载 - \/ - 核 · 内存压力正常/);
  assert.doesNotMatch(root.textContent, /各保留 2 个|官方 0/);
  const codexRow = root.find(n => n.children.some(c => c.attributes['aria-label'] === 'Codex 最大并发上限'));
  assert.deepEqual(codexRow.children.filter(n => n.tagName === 'BUTTON' && /^\d+$/.test(n.textContent)).map(n => n.textContent), ['8', '12', '16', '24']);
  section.destroy();
});

test('concurrency card shows real resources, load throttling and backend provider fields', async t => {
  const doc = {createElement: tag => new Element(tag), createTextNode: text => Object.assign(new Element('text'), {text})};
  const data = {
    dynamic_enabled: true, max_codex_bridges: 12, max_antigravity_turns: 12,
    active_codex: 3, effective_codex_total: 6, effective_codex_worker: 4,
    resource: {mode: 'throttled_load', cpu_busy_pct: 29, cpu_idle_pct: 71, cpu_count: 14,
      load_1m: 14.3, mem_free_pct: 47, mem_available_gb: 11.9, mem_total_gb: 48,
      mem_pressure: 'normal', mem_pressure_raw: 'warn', throttle_reason: 'CPU 负载较高'},
    provider_pools: {
      aiden: {active_total: 3, active: 9, limit_total: 6, effective_limit: 24},
      ark: {active_total: 0, limit_total: 8, rate_limited: true},
      official: {active_total: 0, active: 2, limit_total: 0, effective_limit: 24},
    },
  };
  const net = {request: async () => ({ok: true, json: async () => data, text: async () => JSON.stringify(data)})};
  const section = createConcurrencySection({net, doc});
  t.after(() => section.destroy());
  await section.mount();
  const root = section.element;
  assert.match(root.textContent, /CPU 使用率 29%（空闲 71% · 14 核 · 负载 14\.3）/);
  assert.match(root.textContent, /内存空闲率 47%（可用 11\.9 GB \/ 48 GB · 压力正常）/);
  assert.ok(root.find(n => n.className === 'cn-badge cn-badge-warn' && n.textContent.startsWith('CPU高负载缩容')));
  assert.match(root.textContent, /缩容原因：CPU 负载较高；Codex 生效总上限 6，后台上限 4（配置总上限 12）/);
  assert.match(root.textContent, /Aiden 3\/6 · Ark 0\/8（限流退避）/);
  assert.doesNotMatch(root.textContent, /官方 2|Aiden 9|Aiden 3\/24/);

  // New zero values are valid; a legacy cap must not override a backend cap of zero.
  data.provider_pools.official.active_total = 1;
  data.resource.cpu_busy_pct = 0;
  data.resource.cpu_idle_pct = 100;
  data.resource.mem_free_pct = 0;
  await section.refresh();
  assert.match(root.textContent, /官方 1\/0/);
  assert.match(root.textContent, /CPU 使用率 0%（空闲 100%/);
  assert.match(root.textContent, /内存空闲率 0%/);

  // Null/absent resource fields preserve the old server's diagnostic text.
  data.resource.cpu_busy_pct = null;
  delete data.resource.cpu_idle_pct;
  data.resource.mem_free_pct = null;
  data.resource.throttle_reason = '';
  await section.refresh();
  assert.match(root.textContent, /CPU 负载 14\.3 \/ 14 核/);
  assert.match(root.textContent, /可用内存 11\.9 GB \/ 48 GB（压力正常）/);
  assert.doesNotMatch(root.textContent, /缩容原因：/);

  data.resource.throttle_reason = 'CPU 负载较高';
  data.dynamic_enabled = false;
  await section.refresh();
  assert.doesNotMatch(root.textContent, /缩容原因：/);
  data.dynamic_enabled = true;
  data.effective_codex_total = data.max_codex_bridges;
  await section.refresh();
  assert.doesNotMatch(root.textContent, /缩容原因：/);
});

test('ordinary Aiden team displays and saves local Codex fallback while ordinary roles stay hidden', async t => {
  const {root, save} = await mount(t, undefined, false, {
    codex_profile: '', model_provider: 'aiden_gw', model: 'aiden_gw/gpt-6.1-sol',
    fallback_channels: [{codex_profile: '', model_provider: '', model: 'gpt-6.2-sol', effort: 'medium'}],
  });
  const section = () => root.find(n => n.dataset.section === 'role-fallback-channels');
  assert.match(section().textContent, /备用通道（主通道不可用时按序自动降级，留空服务商即回退本地 Codex）/);
  assert.doesNotMatch(section().textContent, /备用公司通道/);
  const model = section().find(n => n.dataset.fallbackField === 'model');
  model.value = 'gpt-6.1-terra'; model.fire('input');
  assert.deepEqual((await save()).presets[0].roles[0].fallback_channels,
    [{codex_profile: '', model_provider: '', model: 'gpt-6.1-terra', effort: 'medium'}]);
  section().find(n => n.dataset.action === 'delete-fallback-channel').fire('click');
  assert.match(section().textContent, /当前不兜底/);
  assert.equal((await save()).presets[0].roles[0].fallback_channels, undefined);
  const add = section().find(n => n.dataset.action === 'add-fallback-channel');
  assert.equal(add.textContent, '+ 添加备用通道'); add.fire('click');
  const added = section().find(n => n.dataset.fallbackField === 'model');
  added.value = 'gpt-6.2-sol'; added.fire('input');
  assert.equal((await save()).presets[0].roles[0].fallback_channels[0].model, 'gpt-6.2-sol');
  for (const roleOverrides of [
    {model_provider: '', model: ' AIDEN_GW/gpt-6.1-sol '},
    {model_provider: '', fallback_channels: [{model: 'gpt-6.2-sol'}]},
  ]) {
    const mounted = await mount(t, undefined, false, roleOverrides);
    assert.ok(mounted.root.find(n => n.dataset.section === 'role-fallback-channels'));
  }
  const ordinary = await mount(t, undefined);
  assert.equal(ordinary.root.find(n => n.dataset.section === 'role-fallback-channels'), undefined);
});

test('switching preset in compact editor clears stale channel_policy and optional fields', () => {
  const companyPreset = {
    id: 'tiered-dev-company',
    name: '公司gemini 职级梯队',
    mode: 'dynamic',
    coordinator_role: '3-1',
    entry_role: '2-2',
    channel_policy: {mode: 'company_only', on_unavailable: 'pause', allowed_providers: ['aiden_gw'], allowed_profiles: ['ark-connector']},
    proposal_review: {enabled: true},
    roles: [{id: '2-2', mention: '2-2', name: '骨干', host: 'codex', harness: 'cli', model: 'aiden_gw/gemini-4-neon', enabled: true}],
  };
  const privatePreset = {
    id: 'tiered-dev',
    name: '私人gemini 职级梯队',
    mode: 'dynamic',
    coordinator_role: '3-1',
    entry_role: '2-2',
    roles: [{id: '2-2', mention: '2-2', name: '骨干', host: 'antigravity', harness: 'auto', model: 'gemini-4-neon-high', enabled: true}],
  };
  class ModalElement extends Element {
    constructor(tag) {
      super(tag);
      this.classList = {
        add: (...cls) => { this.className = [this.className || '', ...cls].filter(Boolean).join(' '); },
        remove: (...cls) => { this.className = (this.className || '').split(/\s+/).filter(c => c && !cls.includes(c)).join(' '); },
      };
    }
    remove() {
      if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this);
    }
    append(...nodes) {
      for (const n of nodes) { if (n && typeof n === 'object') n.parent = this; }
      this.children.push(...nodes);
    }
    replaceChildren(...nodes) {
      for (const n of nodes) { if (n && typeof n === 'object') n.parent = this; }
      this.children = nodes;
    }
  }
  class OptionEl extends ModalElement {
    constructor(text, value) { super('option'); this.text = text; this.value = value; }
  }
  const scope = vm.createContext({
    document: {createElement: tag => new ModalElement(tag)},
    Option: OptionEl,
    tasks: [],
    _presets: [privatePreset, companyPreset],
  });
  vm.runInContext(frontend.legacy('teams.js'), scope);
  vm.runInContext('teamCatalog.presets = _presets;', scope);
  const draftCfg = scope.cloneTeamData(companyPreset);
  let updates = 0;
  const editor = scope.buildCompactTeamEditor(draftCfg, () => { updates += 1; });
  const privatePill = editor.find(n => n.className?.includes('tm-preset-pill') && n.textContent === '私人gemini 职级梯队');
  assert.ok(privatePill);
  privatePill.fire('click');
  assert.equal(updates, 1);
  assert.equal(draftCfg.id, 'tiered-dev');
  assert.equal(draftCfg.channel_policy, undefined);
  assert.equal('channel_policy' in draftCfg, false);
  assert.equal('proposal_review' in draftCfg, false);
  assert.equal(draftCfg.roles[0].host, 'antigravity');

  // Switching back to company preset restores channel_policy cleanly.
  const companyPill = editor.find(n => n.className?.includes('tm-preset-pill') && n.textContent === '公司gemini 职级梯队');
  companyPill.fire('click');
  assert.deepEqual(JSON.parse(JSON.stringify(draftCfg.channel_policy)), companyPreset.channel_policy);
});

test('mergeSessionTeamDetail propagates and clears channel_policy cleanly', () => {
  const scope = vm.createContext({
    document: {createElement: tag => new Element(tag)},
    tasks: [],
  });
  vm.runInContext(frontend.legacy('teams.js'), scope);
  const policy = {mode: 'company_only', on_unavailable: 'pause', allowed_providers: ['aiden_gw'], allowed_profiles: ['ark-connector']};
  const role = {id: '2-2', mention: '2-2', name: '骨干', color: '#2563eb', host: 'codex', model: 'aiden_gw/gemini-4-neon', level: '2-2', enabled: true, optional: false};
  const task = {
    session_id: 's-1',
    content_stamp: 'v1',
    team: {enabled: true, slim: true, preset_id: 'tiered-dev-company', name: '公司', mode: 'dynamic', roles: [role]},
  };
  scope.mergeSessionTeamDetail(task, {
    stamp: {content: 'v1'},
    team: {enabled: true, slim: false, preset_id: 'tiered-dev-company', name: '公司', mode: 'dynamic', channel_policy: policy, roles: [{...role, prompt: 'p'}]},
  });
  assert.deepEqual(task.team.channel_policy, policy);

  // If full detail no longer has channel_policy, stale policy is removed.
  task.team.slim = true;
  scope.mergeSessionTeamDetail(task, {
    stamp: {content: 'v1'},
    team: {enabled: true, slim: false, preset_id: 'tiered-dev', name: '私人', mode: 'dynamic', roles: [{...role, prompt: 'p'}]},
  });
  assert.equal('channel_policy' in task.team, false);
});

test('openSessionTeamModal preserves channel_policy on edit and removes it when switching to private preset', async () => {
  class ModalElement extends Element {
    constructor(tag) {
      super(tag);
      this.classList = {
        add: (...cls) => { this.className = [this.className || '', ...cls].filter(Boolean).join(' '); },
        remove: (...cls) => { this.className = (this.className || '').split(/\s+/).filter(c => c && !cls.includes(c)).join(' '); },
      };
    }
    remove() {
      if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this);
    }
    append(...nodes) {
      for (const n of nodes) { if (n && typeof n === 'object') n.parent = this; }
      this.children.push(...nodes);
    }
    replaceChildren(...nodes) {
      for (const n of nodes) { if (n && typeof n === 'object') n.parent = this; }
      this.children = nodes;
    }
  }
  class OptionEl extends ModalElement {
    constructor(text, value) { super('option'); this.text = text; this.value = value; }
  }
  const body = new ModalElement('body');
  const submitted = [];
  const policy = {mode: 'company_only', on_unavailable: 'pause', allowed_providers: ['aiden_gw'], allowed_profiles: ['ark-connector']};
  const companyPreset = {
    id: 'tiered-dev-company',
    name: '公司gemini 职级梯队',
    mode: 'dynamic',
    coordinator_role: '2-2',
    entry_role: '2-2',
    channel_policy: policy,
    roles: [{id: '2-2', mention: '2-2', name: '骨干', host: 'codex', harness: 'cli', model: 'aiden_gw/gemini-4-neon', enabled: true, prompt: 'p'}],
  };
  const privatePreset = {
    id: 'tiered-dev',
    name: '私人gemini 职级梯队',
    mode: 'dynamic',
    coordinator_role: '2-2',
    entry_role: '2-2',
    roles: [{id: '2-2', mention: '2-2', name: '骨干', host: 'antigravity', harness: 'auto', model: 'gemini-4-neon-high', enabled: true, prompt: 'p'}],
  };
  const task = {
    session_id: 'sid-co',
    provider: 'codex',
    team: {
      enabled: true,
      preset_id: 'tiered-dev-company',
      name: '公司gemini 职级梯队',
      mode: 'dynamic',
      coordinator_role: '2-2',
      entry_role: '2-2',
      max_hops: 12,
      channel_policy: policy,
      roles: companyPreset.roles,
    },
  };
  const scope = vm.createContext({
    document: {createElement: tag => new ModalElement(tag), body, activeElement: null},
    Option: OptionEl,
    setTimeout,
    clearTimeout,
    tasks: [task],
    selected: 'sid-co',
    _presets: [privatePreset, companyPreset],
    readJson: async res => res.json(),
    fetch: async (url, opts) => {
      if (url === '/api/teams/catalog') return {ok: true, json: async () => ({presets: [privatePreset, companyPreset], roles: []})};
      if (url === '/api/sessions/sid-co/team' && opts?.method === 'POST') {
        const parsed = JSON.parse(opts.body);
        submitted.push(parsed);
        return {ok: true, json: async () => ({ok: true, team: {...task.team, ...parsed.team, preset_id: parsed.team.id}})};
      }
      return {ok: true, json: async () => ({})};
    },
  });
  vm.runInContext(frontend.legacy('teams.js'), scope);
  vm.runInContext('teamCatalog.presets = _presets;', scope);

  // Case 1: Editing without switching preset keeps channel_policy.
  await scope.openSessionTeamModal('sid-co');
  const saveBtn1 = body.find(n => n.tagName === 'BUTTON' && n.textContent === '保存编队变更');
  assert.ok(saveBtn1);
  saveBtn1.fire('click');
  await new Promise(r => setImmediate(r));
  assert.deepEqual(submitted[0].team.channel_policy, policy);

  // Case 2: Switching to private preset pill removes channel_policy before save.
  await scope.openSessionTeamModal('sid-co');
  const privatePill = body.find(n => n.className?.includes('tm-preset-pill') && n.textContent === '私人gemini 职级梯队');
  privatePill.fire('click');
  const saveBtn2 = body.find(n => n.tagName === 'BUTTON' && n.textContent === '保存编队变更');
  saveBtn2.fire('click');
  await new Promise(r => setImmediate(r));
  assert.equal(submitted[1].team.id, 'tiered-dev');
  assert.equal('channel_policy' in submitted[1].team, false);
});

test('operator personal App exemption is explicit, risk-labelled, clone-isolated and removable', async t => {
  const {root, field, save} = await mount(t, {profiles: [], providers: []}, true, {id: 'operator', host: 'codex', harness: 'app', model: 'gpt-6.1-terra', model_provider: '', codex_profile: ''});
  assert.equal(field('allow_operator_personal_app').checked, false);
  assert.ok(root.textContent.includes('屏幕截图'));
  assert.ok(root.textContent.includes('数据出境风险'));
  field('allow_operator_personal_app').checked = true;
  field('allow_operator_personal_app').fire('change');
  assert.equal((await save()).presets[0].channel_policy.allow_operator_personal_app, true);
  root.find(n => n.dataset.action === 'clone-team-preset').fire('click');
  field('allow_operator_personal_app').checked = false;
  field('allow_operator_personal_app').fire('change');
  const data = await save();
  assert.equal(data.presets[0].channel_policy.allow_operator_personal_app, true);
  assert.equal(data.presets[1].channel_policy.allow_operator_personal_app, undefined);
  field('company_only').checked = false;
  field('company_only').fire('change');
  assert.equal(field('allow_operator_personal_app'), undefined);
});


test('compliance sanitize retry renders a safe single-line divider with summary precedence', () => {
  const scope = vm.createContext({document: {createElement: tag => new Element(tag)}, tasks: []});
  vm.runInContext(frontend.legacy('teams.js'), scope);
  for (const [text, reason, expected] of [
    ['<img src=x onerror=alert(1)>已清理', '次要原因', '<img src=x onerror=alert(1)>已清理'],
    ['', '已剔除无关引用', '已剔除无关引用'],
    ['', '', '已由一方合规模型清理敏感引用并换新线程继续'],
  ]) {
    const row = scope.renderTeamEventCard({text, team_meta: {kind: 'compliance_sanitize_retry', reason}}, 's');
    assert.equal(row.className, 'team-mode-divider');
    assert.equal(row.dataset.noticeKind, 'compliance_sanitize_retry');
    assert.deepEqual(row.children.map(n => n.tagName), ['STRONG', 'SPAN']);
    assert.equal(row.children[0].textContent, '合规清理 · 换新重试');
    assert.equal(row.children[1].textContent, ` ${expected}`);
    assert.equal(row.children[1].children.length, 0);
  }
});

test('privacy compliance manual pause shows title and hint without automatic retry countdown', () => {
  const title = '隐私合规拦截 · 需确认处理意见';
  const hint = '该材料为任务刚需，请确认是否使用一方模型继续。';
  const checkpoint = {kind: 'company_channel', checkpoint_id: 'privacy-manual',
    pause_title: title, resume_hint: hint, recovery_mode: 'manual', reason: '任务需要敏感材料',
    auto_resume_until: Date.now() / 1000 + 60};
  const task = {session_id: 'privacy-team', team: {enabled: true, status: 'paused_checkpoint', checkpoint}};
  const scope = vm.createContext({document: {createElement: tag => new Element(tag)}, tasks: [task],
    setTimeout: () => assert.fail('manual pause must not schedule automatic recovery')});
  vm.runInContext(frontend.legacy('teams.js'), scope);
  const event = {team_meta: {...checkpoint, kind: 'checkpoint', checkpoint_kind: 'company_channel'}};
  const card = scope.renderTeamEventCard(event, task.session_id);
  assert.equal(card.find(n => n.className === 'team-checkpoint-title').textContent, title);
  assert.ok(card.textContent.includes(hint));
  assert.equal(card.find(n => n.className === 'team-checkpoint-auto-resume'), undefined);
  assert.doesNotMatch(card.textContent, /倒计时|自动重试|自动继续|正在检测/);
  assert.equal(scope.teamStateSummaryText(task), `${title}。${hint}`);
  assert.equal(scope.buildTeamFlowModel(task, [event]).headline, title);
  assert.deepEqual(card.find(n => n.className === 'team-checkpoint-actions').children.map(n => n.textContent), ['重试继续']);
});
