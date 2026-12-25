'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');

const ROOT = path.resolve(__dirname, '..');

class MockElement {
  constructor(doc, tag) {
    this.doc = doc;
    this.tagName = String(tag || 'div').toUpperCase();
    this.className = '';
    this.id = '';
    this.type = '';
    this.value = '';
    this.disabled = false;
    this.checked = false;
    this.dataset = {};
    this.attrs = {};
    this.children = [];
    this.listeners = new Map();
    this._text = '';
    this.parentElement = null;
  }
  get firstChild() { return this.children[0] || null; }
  get textContent() {
    if (this.tagName === '#TEXT') return this._text;
    return this._text + this.children.map((ch) => ch.textContent).join('');
  }
  set textContent(v) {
    this.children = [];
    this._text = String(v ?? '');
  }
  append(...nodes) {
    for (const node of nodes) {
      if (node == null) continue;
      if (node.parentElement) node.remove();
      node.parentElement = this;
      this.children.push(node);
    }
  }
  removeChild(node) {
    this.children = this.children.filter((ch) => ch !== node);
    node.parentElement = null;
  }
  replaceChildren(...nodes) {
    for (const ch of this.children) ch.parentElement = null;
    this.children = [];
    this._text = '';
    this.append(...nodes);
  }
  remove() { this.parentElement?.removeChild(this); }
  contains(target) {
    return target === this || this.children.some((ch) => ch.contains(target));
  }
  setAttribute(name, value) {
    assert.notEqual(String(name).toLowerCase(), 'style', 'Strict CSP forbids inline style attributes');
    this.attrs[name] = String(value);
  }
  getAttribute(name) { return this.attrs[name] ?? null; }
  addEventListener(type, fn) {
    const list = this.listeners.get(type) || [];
    list.push(fn);
    this.listeners.set(type, list);
  }
  dispatch(type, extra = {}) {
    const list = this.listeners.get(type) || [];
    let out;
    for (const fn of list) {
      out = fn({target: this, currentTarget: this, preventDefault() {}, ...extra});
    }
    return out;
  }
  click() { return this.dispatch('click'); }
  find(pred) {
    if (pred(this)) return this;
    for (const ch of this.children) {
      const hit = ch.find(pred);
      if (hit) return hit;
    }
    return null;
  }
  findAll(pred, out = []) {
    if (pred(this)) out.push(this);
    for (const ch of this.children) ch.findAll(pred, out);
    return out;
  }
}

function makeDoc() {
  const doc = {
    activeElement: null,
    createElement(tag) { return new MockElement(doc, tag); },
    createTextNode(text) {
      const node = new MockElement(doc, '#text');
      node._text = String(text ?? '');
      return node;
    },
  };
  return doc;
}

function makeNet(routes, {transportName = 'local'} = {}) {
  const calls = [];
  return {
    calls,
    transport: {name: transportName},
    async request(url, init = {}) {
      const method = String(init.method || 'GET').toUpperCase();
      const body = typeof init.body === 'string' && init.body ? JSON.parse(init.body) : init.body;
      calls.push({method, url, body, headers: init.headers || {}});
      const handler = typeof routes === 'function' ? routes : routes[`${method} ${url}`];
      const result = typeof handler === 'function' ? await handler({method, url, body, init}) : handler;
      const status = result?.status ?? (result ? 200 : 404);
      const data = result?.data !== undefined ? result.data : (result || {error: `No mock for ${method} ${url}`});
      return {
        ok: status >= 200 && status < 300,
        status,
        async text() { return JSON.stringify(data); },
        async json() { return data; },
      };
    },
  };
}

function makeRecommendedSchedule() {
  return {
    name: '编队实效每周体检',
    enabled: true,
    schedule_kind: 'cron',
    cron_expr: '0 20 * * 0',
    target_kind: 'script_check',
    target_config: {script_type: 'python', condition: 'exit_nonzero', timeout_seconds: 60},
    script_content: 'raise SystemExit(0)\n',
    notify_policy: 'on_trigger',
  };
}

function makeSampleEffectiveness(overrides = {}) {
  return {
    ok: true,
    generated_at: 1735096000,
    window_days: 7,
    split_at: 1734491200,
    overall_grade: 'green',
    sample_ready: true,
    min_sample_runs: 3,
    baseline: {
      run_count: 6,
      node_count: 24,
      session_count: 4,
      duration_p50_ms: 48000,
      duration_p90_ms: 72000,
      avg_parallel_peak: 1.2,
      parallel_run_ratio: 0.33,
      first_pass_ratio: 0.675,
      avg_rework_count: 0.8,
      review_pass_ratio: 0.72,
      node_failure_ratio: 0.08,
      input_tokens: 680000,
      cached_input_tokens: 326400,
      fresh_input_tokens: 353600,
      output_tokens: 32000,
      cache_hit_ratio: 0.48,
      avg_fresh_input_per_node: 14500,
      source: 'orchestration',
    },
    current: {
      run_count: 8,
      node_count: 31,
      session_count: 5,
      duration_p50_ms: 34000,
      duration_p90_ms: 52000,
      avg_parallel_peak: 2.1,
      parallel_run_ratio: 0.75,
      first_pass_ratio: 0.875,
      avg_rework_count: 0.25,
      review_pass_ratio: 0.92,
      node_failure_ratio: 0.03,
      input_tokens: 890000,
      cached_input_tokens: 605200,
      fresh_input_tokens: 284800,
      output_tokens: 41200,
      cache_hit_ratio: 0.68,
      avg_fresh_input_per_node: 9200,
      source: 'orchestration',
    },
    deltas: {
      duration_p50_ms_pct: -0.2917,
      cache_hit_ratio_pp: 0.2,
      avg_fresh_input_per_node_pct: -0.3655,
      first_pass_ratio_pp: 0.2,
      avg_rework_count_delta: -0.55,
      avg_parallel_peak_delta: 0.9,
    },
    feature_adoption: {
      native_control_ratio: 0.84,
      legacy_tag_fallback_ratio: 0.06,
      control_channel_counts: {desktop_mcp: 18, cli_mcp: 10, legacy_tags: 2, none: 1},
      blackboard_session_ratio: 0.88,
      avg_blackboard_version: 3.4,
      handoff_coverage_ratio: 0.91,
      dag_dependency_run_ratio: 0.625,
      task_isolation_rotation_count: 7,
      intra_turn_reuse_count: 15,
    },
    alerts: [],
    golden_baseline: {
      available: true,
      mode: 'live',
      sample: 'core',
      pass_rate: 1.0,
      passed_tasks: 5,
      total_tasks: 5,
      defect_escape_rate: 0.0,
      p50_duration_ms: 12400,
      avg_scarce_tokens: 3800,
      updated_at: 1735095000,
      gate_passed: true,
    },
    schedule_status: {
      enabled: false,
      job_id: null,
      name: null,
      status: null,
      cron: null,
      next_run_at: null,
      last_run_at: null,
      last_status: null,
      recommended_schedule: makeRecommendedSchedule(),
    },
    ...overrides,
  };
}

test('formatters handle duration, percent, tokens, null safety, and exact ratio deltas', async () => {
  const mod = await import('../web/src/settings/teams-effectiveness.js');
  assert.equal(mod.formatDurationMs(null), '—');
  assert.equal(mod.formatDurationMs(450), '450 ms');
  assert.equal(mod.formatDurationMs(4200), '4.20 s');
  assert.equal(mod.formatDurationMs(12500), '12.5 s');
  assert.equal(mod.formatDurationMs(125000), '2m 5s');
  assert.equal(mod.formatPercent(null), '—');
  assert.equal(mod.formatPercent(0.684), '68.4%');
  assert.equal(mod.formatTokenCount(null), '—');
  assert.equal(mod.formatTokenCount(9200), '9.20k');
  assert.equal(mod.formatTokenCount(1450000), '1.45M');

  assert.deepEqual(mod.formatDeltaPct(null), {text: '—', tone: 'neutral'});
  assert.deepEqual(mod.formatDeltaPct(-0.25, {lowerIsBetter: true}), {text: '-25.0%', tone: 'good'});
  assert.deepEqual(mod.formatDeltaPct(0.18, {lowerIsBetter: true}), {text: '+18.0%', tone: 'bad'});
  assert.deepEqual(mod.formatDeltaPct(2.5, {lowerIsBetter: true}), {text: '+250.0%', tone: 'bad'});
  assert.deepEqual(mod.formatDeltaPp(null), {text: '—', tone: 'neutral'});
  assert.deepEqual(mod.formatDeltaPp(0.005, {lowerIsBetter: false}), {text: '+0.5 pp', tone: 'good'});
  assert.deepEqual(mod.formatDeltaPp(0.20, {lowerIsBetter: false}), {text: '+20.0 pp', tone: 'good'});
  assert.deepEqual(mod.formatDeltaPp(-0.052, {lowerIsBetter: false}), {text: '-5.2 pp', tone: 'bad'});
  assert.deepEqual(mod.formatDeltaNum(-0.55, {lowerIsBetter: true}), {text: '-0.55', tone: 'good'});
  assert.deepEqual(mod.formatDeltaNum(0.9, {lowerIsBetter: false}), {text: '+0.90', tone: 'good'});
  assert.equal(mod.getGradeMeta('green').label, '运行健康');
  assert.equal(mod.getGradeMeta('yellow').label, '需关注');
  assert.equal(mod.getGradeMeta('red').label, '存在劣化告警');
  assert.equal(mod.getGradeMeta('insufficient_sample').label, '样本积累中');
});

test('renders green, yellow, red, and insufficient_sample states accurately', async () => {
  const {createTeamsEffectivenessView} = await import('../web/src/settings/teams-effectiveness.js');
  const cases = [
    {
      grade: 'green',
      label: '运行健康',
      sample_ready: true,
      alerts: [],
      expectText: '未检测到明显劣化或静默回退',
    },
    {
      grade: 'yellow',
      label: '需关注',
      sample_ready: true,
      alerts: [{
        severity: 'yellow',
        title: '白板活跃率偏低',
        detail: '近 7 天仅 25% 会话写入白板',
        suggestion: '在复杂多角色任务开始时先沉淀目标与约束到白板',
      }],
      expectText: '白板活跃率偏低',
    },
    {
      grade: 'red',
      label: '存在劣化告警',
      sample_ready: true,
      alerts: [{
        severity: 'red',
        title: '原生工具静默回退过高',
        detail: '标签回退占比达到 45%',
        suggestion: '检查桌面插件 1.2.0 与控制通道票据注册状态',
      }],
      expectText: '原生工具静默回退过高',
    },
    {
      grade: 'insufficient_sample',
      label: '样本积累中',
      sample_ready: false,
      current: {run_count: 2, node_count: 6},
      alerts: [],
      expectText: '当前样本量不足（本期已采集 2 轮，达标门槛 3 轮）',
    },
  ];

  for (const tc of cases) {
    const doc = makeDoc();
    const container = doc.createElement('div');
    const net = makeNet({
      'GET /api/teams/effectiveness?window_days=7': {
        data: makeSampleEffectiveness({
          overall_grade: tc.grade,
          sample_ready: tc.sample_ready,
          alerts: tc.alerts,
          current: tc.current ? {...makeSampleEffectiveness().current, ...tc.current} : makeSampleEffectiveness().current,
        }),
      },
    });
    const view = createTeamsEffectivenessView({net, doc});
    await view.mount(container);

    const badge = container.find((n) => n.className.includes('tm-eff-grade-badge'));
    assert.ok(badge, `grade badge missing for ${tc.grade}`);
    assert.equal(badge.textContent, tc.label);
    assert.equal(badge.dataset.grade, tc.grade);
    assert.ok(container.textContent.includes(tc.expectText), `expected text missing for ${tc.grade}`);

    if (tc.grade === 'insufficient_sample') {
      assert.ok(!container.textContent.includes('未检测到明显劣化或静默回退'), 'must not fake green banner when sample insufficient');
    }
    if (tc.alerts.length) {
      const alertNode = container.find((n) => n.className.includes('tm-eff-alert-item'));
      assert.ok(alertNode);
      assert.ok(alertNode.textContent.includes(tc.alerts[0].detail));
      assert.ok(alertNode.textContent.includes(tc.alerts[0].suggestion));
    }
    view.destroy();
  }
});

test('renders 4 core cards with zero placeholder degradation, exact ratio scales, golden baseline, and window switcher', async () => {
  const {createTeamsEffectivenessView} = await import('../web/src/settings/teams-effectiveness.js');
  const doc = makeDoc();
  const container = doc.createElement('div');

  const net = makeNet((req) => {
    if (req.url === '/api/teams/effectiveness?window_days=7') {
      return {data: makeSampleEffectiveness({golden_baseline: {available: false}})};
    }
    if (req.url === '/api/teams/effectiveness?window_days=30') {
      return {
        data: makeSampleEffectiveness({
          window_days: 30,
          deltas: {
            duration_p50_ms_pct: 2.5,
            cache_hit_ratio_pp: 0.005,
            avg_fresh_input_per_node_pct: -0.3655,
            first_pass_ratio_pp: 0.20,
            avg_rework_count_delta: -0.55,
            avg_parallel_peak_delta: 0.9,
          },
        }),
      };
    }
    return {status: 404, data: {error: 'unexpected'}};
  });

  const view = createTeamsEffectivenessView({net, doc});
  await view.mount(container);

  // 4 core cards present and zero metric values degrade to '—'
  for (const cardKey of ['speed', 'quality', 'tokens', 'adoption']) {
    const card = container.find((n) => n.dataset?.effCard === cardKey);
    assert.ok(card, `missing card ${cardKey}`);
    const vals = card.findAll((n) => n.className === 'tm-eff-metric-val');
    assert.ok(vals.length >= 3, `card ${cardKey} should have metric values`);
    for (const v of vals) {
      assert.notEqual(v.textContent.trim(), '—', `card ${cardKey} has unexpected placeholder value`);
    }
  }
  assert.ok(container.textContent.includes('本期 8 轮 / 31 步 · 上期 6 轮'));
  // Speed card
  assert.ok(container.textContent.includes('34.0 s'));
  assert.ok(container.textContent.includes('上期 48.0 s'));
  assert.ok(container.textContent.includes('-29.2%'));
  assert.ok(container.textContent.includes('2.10 路'));
  assert.ok(container.textContent.includes('+0.90'));
  assert.ok(container.textContent.includes('75.0%'));
  // Quality card
  assert.ok(container.textContent.includes('87.5%'));
  assert.ok(container.textContent.includes('+20.0 pp'));
  assert.ok(container.textContent.includes('0.25 次/轮'));
  assert.ok(container.textContent.includes('-0.55'));
  assert.ok(container.textContent.includes('92.0%'));
  assert.ok(container.textContent.includes('3.0%'));
  // Tokens card
  assert.ok(container.textContent.includes('68.0%'));
  assert.ok(container.textContent.includes('9.20k'));
  assert.ok(container.textContent.includes('-36.5%'));
  assert.ok(container.textContent.includes('41.2k'));
  // Adoption card
  assert.ok(container.textContent.includes('84.0% / 回退 6.0%'));
  assert.ok(container.textContent.includes('88.0% · 均 v3.4'));
  assert.ok(container.textContent.includes('91.0%'));
  assert.ok(container.textContent.includes('62.5%'));
  assert.ok(container.textContent.includes('换脑 7 次 / 复用 15 次'));
  assert.ok(container.textContent.includes('尚未记录黄金基准基线'));

  // Switch to 30 days -> populates golden baseline & verifies extreme pct + small pp scales
  const btn30 = container.find((n) => n.dataset?.windowDays === '30');
  assert.ok(btn30);
  btn30.click();
  await new Promise((r) => setTimeout(r, 15));

  assert.equal(net.calls.length, 2);
  assert.equal(net.calls[1].url, '/api/teams/effectiveness?window_days=30');
  assert.ok(container.textContent.includes('+250.0%'), 'duration_p50_ms_pct=2.5 must render +250.0%');
  assert.ok(container.textContent.includes('+0.5 pp'), 'cache_hit_ratio_pp=0.005 must render +0.5 pp');
  assert.ok(container.textContent.includes('+20.0 pp'), 'first_pass_ratio_pp=0.20 must render +20.0 pp');
  assert.ok(container.textContent.includes('实机模型评测（core）'));
  assert.ok(container.textContent.includes('100.0% (5/5)'));
  assert.ok(container.textContent.includes('12.4 s'));

  view.destroy();
});

test('weekly schedule actions invoke create, pause, resume, and run-now APIs with real script_check spec', async () => {
  const {createTeamsEffectivenessView} = await import('../web/src/settings/teams-effectiveness.js');
  const doc = makeDoc();
  const container = doc.createElement('div');
  const notices = [];

  let currentSchedule = {
    enabled: false,
    job_id: null,
    name: null,
    status: null,
    cron: null,
    next_run_at: null,
    last_run_at: null,
    last_status: null,
    recommended_schedule: makeRecommendedSchedule(),
  };

  const net = makeNet((req) => {
    if (req.method === 'GET' && req.url.startsWith('/api/teams/effectiveness')) {
      return {data: makeSampleEffectiveness({schedule_status: currentSchedule})};
    }
    if (req.method === 'POST' && req.url === '/api/schedules') {
      currentSchedule = {
        enabled: true,
        job_id: 'sched_aabbccddeeff',
        name: '编队实效每周体检',
        status: 'active',
        cron: '0 20 * * 0',
        next_run_at: 1735524000,
        last_run_at: null,
        last_status: null,
        recommended_schedule: makeRecommendedSchedule(),
      };
      return {data: {ok: true, job_id: 'sched_aabbccddeeff'}};
    }
    if (req.method === 'POST' && req.url === '/api/schedules/sched_aabbccddeeff/pause') {
      currentSchedule = {...currentSchedule, enabled: false, status: 'paused'};
      return {data: {ok: true}};
    }
    if (req.method === 'POST' && req.url === '/api/schedules/sched_aabbccddeeff/resume') {
      currentSchedule = {...currentSchedule, enabled: true, status: 'active'};
      return {data: {ok: true}};
    }
    if (req.method === 'POST' && req.url === '/api/schedules/sched_aabbccddeeff/run-now') {
      currentSchedule = {...currentSchedule, last_run_at: 1735097000, last_status: 'ok'};
      return {data: {ok: true}};
    }
    return {status: 404, data: {error: 'unexpected'}};
  }, {transportName: 'relay'});

  const view = createTeamsEffectivenessView({net, doc, isRelay: true, onNotify: (m) => notices.push(m)});
  await view.mount(container);

  // 1. Enable weekly checkup -> submits recommended_schedule verbatim
  const enableBtn = container.find((n) => n.dataset?.action === 'eff-schedule-enable');
  assert.ok(enableBtn);
  assert.equal(enableBtn.disabled, false);
  await enableBtn.click();
  const createCall = net.calls.find((c) => c.method === 'POST' && c.url === '/api/schedules');
  assert.ok(createCall, 'POST /api/schedules should be called');
  assert.equal(createCall.body.name, '编队实效每周体检');
  assert.equal(createCall.body.cron_expr, '0 20 * * 0');
  assert.equal(createCall.body.target_kind, 'script_check');
  assert.equal('command' in createCall.body, false, 'must never send legacy command field');

  // 2. Active state -> Pause & Run Now buttons
  const pauseBtn = container.find((n) => n.dataset?.action === 'eff-schedule-pause');
  const runNowBtn = container.find((n) => n.dataset?.action === 'eff-schedule-run-now');
  assert.ok(pauseBtn && runNowBtn);
  await runNowBtn.click();
  assert.ok(net.calls.some((c) => c.method === 'POST' && c.url === '/api/schedules/sched_aabbccddeeff/run-now'));

  const pauseBtn2 = container.find((n) => n.dataset?.action === 'eff-schedule-pause');
  await pauseBtn2.click();
  assert.ok(net.calls.some((c) => c.method === 'POST' && c.url === '/api/schedules/sched_aabbccddeeff/pause'));

  // 3. Paused state -> Resume button
  const resumeBtn = container.find((n) => n.dataset?.action === 'eff-schedule-resume');
  assert.ok(resumeBtn);
  await resumeBtn.click();
  assert.ok(net.calls.some((c) => c.method === 'POST' && c.url === '/api/schedules/sched_aabbccddeeff/resume'));

  assert.equal(notices.length, 4);
  view.destroy();
});

test('missing recommended_schedule disables enable button and refuses to POST invalid payload', async () => {
  const {createTeamsEffectivenessView} = await import('../web/src/settings/teams-effectiveness.js');
  const doc = makeDoc();
  const container = doc.createElement('div');
  const net = makeNet({
    'GET /api/teams/effectiveness?window_days=7': {
      data: makeSampleEffectiveness({
        schedule_status: {
          enabled: false,
          job_id: null,
          name: null,
          status: null,
          cron: null,
          next_run_at: null,
          last_run_at: null,
          last_status: null,
          recommended_schedule: null,
        },
      }),
    },
  });

  const view = createTeamsEffectivenessView({net, doc});
  await view.mount(container);

  const enableBtn = container.find((n) => n.dataset?.action === 'eff-schedule-enable');
  assert.ok(enableBtn);
  assert.equal(enableBtn.disabled, true, 'enable button must be disabled when recommended_schedule is missing');

  // Even if triggered programmatically, must not POST /api/schedules
  await enableBtn.click();
  assert.equal(net.calls.some((c) => c.method === 'POST' && c.url === '/api/schedules'), false);
  assert.ok(container.textContent.includes('请先刷新页面获取巡检配置'));
  view.destroy();
});

test('createTeamsTab defaults to config subtab and switches cleanly to effectiveness in relay mode', async () => {
  const {createTeamsTab} = await import('../web/src/settings/teams-tab.js');
  const doc = makeDoc();
  const container = doc.createElement('div');
  const net = makeNet({
    'GET /api/teams/catalog': {
      data: {
        presets: [{
          id: 'p1',
          name: '默认编队',
          mode: 'dynamic',
          coordinator_role: 'lead',
          roles: [{id: 'r1', mention: 'lead', name: '总控', host: 'codex', enabled: true}],
        }],
        roles: [],
        host_hints: {},
      },
    },
    'GET /api/models': {data: {models: [], codex_channels: {profiles: [], providers: []}}},
    'GET /api/teams/effectiveness?window_days=7': {data: makeSampleEffectiveness()},
  }, {transportName: 'relay'});

  const tab = createTeamsTab({net, doc, isRelay: true});
  await tab.mount(container);

  // Default subtab is config
  const configBtn = container.find((n) => n.dataset?.subtab === 'config');
  const effBtn = container.find((n) => n.dataset?.subtab === 'effectiveness');
  assert.ok(configBtn && effBtn);
  assert.equal(configBtn.getAttribute('aria-selected'), 'true');
  assert.equal(effBtn.getAttribute('aria-selected'), 'false');
  assert.ok(container.find((n) => n.dataset?.action === 'save-teams-catalog'));
  assert.equal(net.calls.some((c) => c.url.includes('/api/teams/effectiveness')), false);

  // Switch to effectiveness subtab (works in relay mode too)
  effBtn.click();
  await new Promise((r) => setTimeout(r, 15));

  assert.ok(net.calls.some((c) => c.url === '/api/teams/effectiveness?window_days=7'));
  const effRoot = container.find((n) => n.className.includes('tm-eff-root'));
  assert.ok(effRoot);
  assert.equal(effRoot.dataset.relay, '1');
  assert.ok(container.textContent.includes('运行健康'));

  // Switch back to config
  const configBtn2 = container.find((n) => n.dataset?.subtab === 'config');
  configBtn2.click();
  assert.ok(container.find((n) => n.dataset?.action === 'save-teams-catalog'));

  tab.destroy();
});

test('static CSP security guard: zero innerHTML and zero inline style attributes', () => {
  const files = [
    'web/src/settings/teams-effectiveness.js',
    'web/src/settings/teams-tab.js',
    'web/src/settings/api.js',
  ];
  for (const rel of files) {
    const raw = fs.readFileSync(path.join(ROOT, rel), 'utf8');
    const codeOnly = raw.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');
    assert.equal(/\b(innerHTML|outerHTML|insertAdjacentHTML)\b/.test(codeOnly), false, `${rel} must not use innerHTML`);
    assert.equal(/setAttribute\(\s*['"]style['"]/.test(codeOnly), false, `${rel} must not set inline style attribute`);
    assert.equal(/\.style\s*[.=]/.test(codeOnly), false, `${rel} must not mutate .style directly`);
  }
});
