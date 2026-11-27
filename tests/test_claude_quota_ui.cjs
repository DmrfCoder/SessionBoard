const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {test} = require('node:test');

const html = fs.readFileSync(process.env.DASHBOARD_HTML || 'assets/dashboard.html', 'utf8');

function section(start, end) {
  const a = html.indexOf(start), b = html.indexOf(end, a);
  assert.ok(a >= 0 && b > a, `Missing slice: ${start} -> ${end}`);
  return html.slice(a, b);
}

function makeNode(tag) {
  const listeners = new Map();
  return {
    tag,
    children: [],
    className: '',
    textContent: '',
    title: '',
    type: '',
    style: {},
    listeners,
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    addEventListener(type, fn) { listeners.set(type, fn); },
  };
}

function quotaFixture() {
  const elements = new Map();
  const requests = [];
  const timers = [];
  const cleared = [];
  let nextTimerId = 1;
  let claudeReply = {windows: [], sampledAt: null};
  let agyReply = {windows: [], sampledAt: null};

  const scope = {
    Date,
    Math,
    Number,
    Object,
    Array,
    numberFormat: new Intl.NumberFormat('zh-CN'),
    setTimeout(fn, delay) {
      const id = nextTimerId++;
      timers.push({id, fn, delay});
      return id;
    },
    clearTimeout(id) {
      cleared.push(id);
    },
    $: id => {
      if (!elements.has(id)) elements.set(id, makeNode('div'));
      return elements.get(id);
    },
    document: {createElement: makeNode},
    fetch: async url => {
      requests.push(url);
      const data = url.startsWith('/api/claude-usage-limits') ? claudeReply : agyReply;
      return {ok: true, text: async () => JSON.stringify(data)};
    },
  };
  vm.createContext(scope);
  vm.runInContext([
    section('  function quotaWindowName(', '  async function loadModels('),
    section('  async function readJson(', '  function newDraftId('),
  ].join('\n'), scope);

  return {
    scope,
    elements,
    requests,
    timers,
    cleared,
    setClaude: data => { claudeReply = data; },
    setAgy: data => { agyReply = data; },
  };
}

test('loadClaudeUsage and loadAntigravityUsage schedule follow-up poll even when stale windows exist with sampling=true', async () => {
  const f = quotaFixture();
  const sixHoursAgo = Date.now() / 1000 - 6 * 3600;
  f.setClaude({
    sampledAt: sixHoursAgo,
    sampling: true,
    windows: [
      {windowDurationMins: 300, remainingPercent: 100},
      {windowDurationMins: 10080, remainingPercent: 36},
    ],
  });
  await f.scope.loadClaudeUsage(false);
  assert.equal(f.timers.length, 1, 'Claude must schedule follow-up poll even when stale windows are displayed');
  assert.equal(f.timers[0].delay, 3200);
  const claudeContainer = f.elements.get('claude-quota-windows');
  assert.equal(claudeContainer.children.length, 3);
  assert.equal(claudeContainer.children[2].tag, 'button');
  assert.equal(claudeContainer.children[2].className, 'quota-age quota-jump');
  assert.match(claudeContainer.children[2].textContent, /更新于 6 小时前 · App 未提供重置时间/);

  // Re-calling clears the previous pending timer so timers never stack
  const firstId = f.timers[0].id;
  f.setClaude({
    sampledAt: Date.now() / 1000 - 10,
    sampling: false,
    windows: [
      {windowDurationMins: 300, remainingPercent: 0, resetsAt: Date.now() / 1000 + 3600},
      {windowDurationMins: 10080, remainingPercent: 19, resetsAt: Date.now() / 1000 + 86400},
    ],
    extraModels: [{model: 'Fable', remainingPercent: 9}],
  });
  await f.timers[0].fn();
  assert.ok(f.cleared.includes(firstId), 'follow-up poll must clear prior Claude retry timer');
  assert.equal(f.timers.length, 1, 'no new timer once sampling finishes');
  assert.equal(claudeContainer.children[0].children[1].textContent, '0%');
  assert.equal(claudeContainer.children[1].children[1].textContent, '19%');

  // Same bug fix verified for Antigravity: stale windows + sampling=true still polls 3500ms later
  f.setAgy({
    sampledAt: sixHoursAgo,
    sampling: true,
    planTier: 'Pro',
    windows: [
      {windowDurationMins: 300, remainingPercent: 80, resetsAt: Date.now() / 1000 + 3600},
    ],
  });
  await f.scope.loadAntigravityUsage(false);
  assert.equal(f.timers.length, 2, 'Antigravity must schedule follow-up poll even when stale windows exist');
  assert.equal(f.timers[1].delay, 3500);
  const agyId = f.timers[1].id;
  f.setAgy({
    sampledAt: Date.now() / 1000 - 5,
    sampling: false,
    planTier: 'Pro',
    windows: [
      {windowDurationMins: 300, remainingPercent: 72, resetsAt: Date.now() / 1000 + 3600},
    ],
  });
  await f.timers[1].fn();
  assert.ok(f.cleared.includes(agyId), 'follow-up poll must clear prior Antigravity retry timer');
  assert.equal(f.elements.get('antigravity-quota-windows').children[0].children[1].textContent, '72%');
});

test('Claude quota supports click-to-refresh (?refresh=1), extraModels tooltip, empty states, and low-quota alert styling', async () => {
  const f = quotaFixture();
  const container = f.scope.$('claude-quota-windows');
  const seenStatesDuringForce = [];

  // Initial render with extraModels and low 5h quota (0%) + normal 7d quota (19%)
  f.setClaude({
    sampledAt: Date.now() / 1000 - 120,
    windows: [
      {windowDurationMins: 300, remainingPercent: 0, resetsAt: Date.now() / 1000 + 3600},
      {windowDurationMins: 10080, remainingPercent: 19, resetsAt: Date.now() / 1000 + 86400},
    ],
    extraModels: [{model: 'Fable', remainingPercent: 9}],
  });
  await f.scope.loadClaudeUsage(false);
  assert.equal(container.children[0].className, 'quota-window alert', '0% remaining must carry .alert');
  assert.equal(container.children[1].className, 'quota-window', '19% remaining must not carry .alert');
  const ageBtn = container.children[2];
  assert.equal(ageBtn.title, '点击立即从 claude 刷新最新配额（子模型周剩余：Fable 9%）');
  assert.match(f.elements.get('claude-quota').title, /子模型周剩余：Fable 9%/);

  // Boundary check for 15% vs 16%
  const boundary = f.scope.quotaLines([
    {windowDurationMins: 300, remainingPercent: 15},
    {windowDurationMins: 10080, remainingPercent: 16},
  ]);
  assert.equal(boundary[0].className, 'quota-window alert');
  assert.equal(boundary[1].className, 'quota-window');

  // Click age button -> triggers ?refresh=1 and displays "正在同步配额…" while in flight
  const origFetch = f.scope.fetch;
  f.scope.fetch = async url => {
    seenStatesDuringForce.push(container.children[0]?.textContent);
    return origFetch(url);
  };
  await ageBtn.listeners.get('click')();
  assert.equal(seenStatesDuringForce[0], '正在同步配额…');
  assert.equal(f.requests.at(-1), '/api/claude-usage-limits?refresh=1');

  // Empty states: authRequired and cliMissing
  f.setClaude({windows: [], sampledAt: null, authRequired: true});
  await f.scope.loadClaudeUsage(false);
  assert.match(container.children[0].textContent, /终端运行 claude 登录后显示/);
  assert.equal(container.children[1].textContent, '点此同步');

  f.setClaude({windows: [], sampledAt: null, cliMissing: true});
  await f.scope.loadClaudeUsage(false);
  assert.match(container.children[0].textContent, /未安装 claude 命令行/);
});

test('dashboard CSS fixes .quota-age.quota-jump 11px sizing and styles .quota-window.alert strong in red', () => {
  const jumpIdx = html.indexOf('.quota-jump{');
  const ageJumpIdx = html.indexOf('.quota-age.quota-jump{');
  assert.ok(jumpIdx > 0 && ageJumpIdx > jumpIdx, '.quota-age.quota-jump must override .quota-jump later in stylesheet');
  const ageJumpRule = html.slice(ageJumpIdx, html.indexOf('}', ageJumpIdx) + 1);
  assert.match(ageJumpRule, /font-size:11px/);
  assert.match(ageJumpRule, /font-weight:500/);
  assert.match(ageJumpRule, /color:#788898/);
  assert.match(html, /\.quota-age\.quota-jump:hover\{color:#184a75;text-decoration:underline\}/);
  assert.match(html, /\.quota-window\.alert strong\{color:#b3453b\}/);
});
