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

const code = [
  section('  async function fetchBoardJson(', '  const $=id=>'),
  section('  const CLAUDE_MODELS=', '  $(\'model-select\').addEventListener('),
  section('  function providerName(', '  // Running:'),
  section('  function claudeSettings(', '  function applyCachedConversation('),
  section('  function optimisticItems(', '  function renderConversation('),
  section('  async function refreshFollowup(', '  function refresh(){'),
  section('  async function sendFollowup(', '  function newRequestId('),
  section('  async function readJson(', '  function newDraftId('),
  section('  let approvalAttempt=null;', '  async function decide('),
].join('\n');

function node(tag) {
  return {
    tag, children: [], dataset: {}, className: '', textContent: '', value: '', hidden: false, disabled: false, checked: false,
    classList: {
      classes: new Set(),
      add(c) { this.classes.add(c); },
      remove(c) { this.classes.delete(c); },
      toggle(c, on) { if (on === undefined ? !this.classes.has(c) : on) this.classes.add(c); else this.classes.delete(c); },
    },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    addEventListener() {}, setAttribute() {},
  };
}

class FakeOption {
  constructor(text, value) {
    this.tag = 'option';
    this.text = text;
    this.value = value;
  }
}

function fixture(taskValues = {}) {
  const controls = new Map();
  const task = {
    session_id: 'agy-session-1',
    native_session_id: 'a1b2c3d4-0000-4000-8000-000000000001',
    provider: 'antigravity',
    status: 'completed',
    model: 'gemini-4-neon-high',
    resume_command: 'cd /work/demo && agy --conversation a1b2c3d4-0000-4000-8000-000000000001',
    ...taskValues,
  };
  let getState = {status: 'running', client_request_id: 'req-agy-1'};
  let postResult = {ok: true, client_request_id: 'req-agy-1', queued: false};
  let posts = 0;
  const scope = {
    AbortController, setTimeout, clearTimeout, Option: FakeOption,
    location: {hostname: '127.0.0.1'},
    boardBase: '', selected: 'agy-session-1', draft: null, quote: null,
    tasks: [task], followup: null, busy: false, interruptBusy: false, pendingPhotos: [],
    antigravityStatus: {transport_mode: 'cli', sidecar_connected: false}, transportSwitching: false,
    interruptNotice: '', chosenModel: '', chosenEffort: '', settingsSignature: '', modelCatalog: [],
    confirmationBySession: new Map(), optimisticBySession: new Map(), questionGroups: [],
    document: {
      createElement: node,
      createTextNode: text => ({tag: '#text', textContent: text}),
    },
    hostIcon: () => node('icon'),
    $: id => { if (!controls.has(id)) controls.set(id, node('control')); return controls.get(id); },
    renderConversation() {}, showTask() {},
    fetch: async (url, options = {}) => {
      assert.equal(url, '/api/sessions/agy-session-1/followup');
      if (options.method === 'POST') {
        posts++;
        if (postResult instanceof Error) throw postResult;
        return {ok: postResult.httpOk !== false, json: async () => postResult, text: async () => JSON.stringify(postResult)};
      }
      return {ok: true, json: async () => ({followup: getState}), text: async () => JSON.stringify({followup: getState})};
    },
  };
  vm.createContext(scope);
  vm.runInContext(code, scope);
  const item = {sessionId: 'agy-session-1', requestId: 'req-agy-1', text: '继续优化', photos: [],
    imageIds: [], state: 'pending', error: '', baselineCount: 0};
  scope.optimisticItems('agy-session-1').push(item);
  const bubble = () => scope.optimisticNode(item);
  return {
    scope, item, task, controls, posts: () => posts,
    status: () => bubble().children[0].children[1].textContent,
    retries: () => bubble().children[0].children.filter(child => child.tag === 'button' && child.className === 'retry-button'),
    get: state => { getState = state; }, post: result => { postResult = result; },
  };
}

test('Antigravity removes legacy standby/away controls, enables follow-up model/effort picker, and exposes terminal resume command', () => {
  for (const legacyId of ['id="claude-controls"', 'id="standby-select"', 'id="standby-release"', 'id="away-mode"', 'id="remote-allow"']) {
    assert.ok(!html.includes(legacyId), `legacy control must be removed: ${legacyId}`);
  }
  assert.ok(!html.includes('会话空闲（待命窗口已结束或已关闭）'));
  assert.ok(!html.includes('伴随进程：当前未连接'));

  const f = fixture();
  f.scope.renderComposer(f.task);
  assert.equal(f.controls.get('relay-state').textContent, 'Antigravity · Turbo CLI 就绪');
  assert.equal(f.controls.get('settings-toggle').disabled, false);
  assert.equal(f.controls.get('model-select').disabled, false);
  assert.equal(f.controls.get('effort-select').disabled, false);
  assert.ok(f.controls.get('model-select').children.some(opt => opt.value === 'gemini-4-neon-xhigh'));
  assert.ok(f.controls.get('effort-select').children.some(opt => opt.value === 'xhigh'));
  assert.equal(f.controls.get('copy-screen').hidden, false);
  assert.match(f.controls.get('copy-screen').dataset.cmd, /agy --conversation a1b2c3d4/);
  assert.equal(f.scope.antigravityStateText(f.task), '');
});

test('Antigravity model formatting, CLI badge rendering, file URI helper, and multi-select questions', async () => {
  const f = fixture({status: 'running', desktop_awaiting_question: true});
  assert.equal(f.scope.antigravityModelName('gemini-4-neon-xhigh'), 'Gemini 4 Neon · 超高');
  assert.equal(f.scope.antigravityModelName('gemini-4-carbon-high'), 'Gemini 4 Carbon · 高');
  assert.equal(f.scope.antigravityModelName('gemini-4-pro'), 'Gemini 4 Pro');
  assert.equal(f.scope.antigravityModelName('auto'), 'Auto');
  assert.match(f.scope.antigravityStateText(f.task), /桌面端等待你回答提问/);

  Object.assign(f.scope, {
    finalOnly: false,
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    boardPath: p => p,
    assistantLabel: (label) => { label.textContent = '最终回复'; },
    renderMarkdown: (el, src) => { el.textContent = src; },
  });
  vm.runInContext([
    section('  // Running:', '  const listModeKey='),
    section('  function formatFileUri(', '  function renderMarkdown('),
    section('  function copyButton(', '  // How many server messages'),
  ].join('\n'), f.scope);
  assert.equal(f.scope.taskStatusLabel({status: 'completed', standby_until: Date.now() / 1000 + 300}), '已完成');
  assert.equal(f.scope.taskStatusLabel({status: 'running', awaiting: 'question'}), '待回答');
  assert.equal(f.scope.formatFileUri('file:///Users/demo/proj/server.py#L12-L34'), '/Users/demo/proj/server.py:12-34');

  const cliNode = f.scope.messageNode({role: 'assistant', phase: 'final_answer', text: 'CLI 续写结论', via_cli: true});
  const badges = cliNode.children[0].children.filter(c => c.className && c.className.includes('cli-badge'));
  assert.equal(badges.length, 1);
  assert.equal(badges[0].textContent, 'CLI');

  // Verify native multi-select checkboxes + custom answer in renderQuestions
  const forms = node('div');
  const submitted = [];
  const qScope = {
    selected: 'agy-session-1', tasks: [f.task],
    $: id => id === 'question-forms' ? forms : f.scope.$(id),
    document: {createElement(tag) {
      const el = node(tag);
      el.listeners = new Map();
      el.addEventListener = (t, fn) => el.listeners.set(t, fn);
      el.querySelectorAll = () => el.children.filter(c => c.tag === 'label').map(l => l.children[0]);
      return el;
    }},
    questionGroups: [{
      kind: 'antigravity', id: 'qt-1', turn_id: 'qt-1',
      questions: [{id: 'q0', question: '选择模块（可多选）', multi: true, options: [{label: '前端'}, {label: '后端'}]}],
    }],
    questionSignature: '', questionConnected: true, questionDrafts: new Map(), questionSends: new Map(),
    renderComposer() {}, newRequestId: () => 'req-q-multi',
    readJson: f.scope.readJson, responseProblem: f.scope.responseProblem,
    async refreshQuestions() {}, async refreshMessages() {},
    async fetch(url, opts) {
      submitted.push([url, JSON.parse(opts.body)]);
      return {ok: true, text: async () => '{"ok":true,"notice":"已提交"}'};
    },
  };
  vm.createContext(qScope);
  vm.runInContext(section('  function renderQuestions(', '  async function refreshQuestions('), qScope);
  qScope.renderQuestions();
  const field = forms.children[0].children[0];
  const cb1 = field.children[1].children[0], cb2 = field.children[2].children[0], custom = field.children[3];
  assert.equal(cb1.type, 'checkbox');
  assert.equal(cb2.type, 'checkbox');
  cb1.checked = true; cb1.listeners.get('change')();
  cb2.checked = true; cb2.listeners.get('change')();
  custom.value = '测试集'; custom.listeners.get('input')();
  await forms.children[0].listeners.get('submit')({preventDefault() {}});
  assert.equal(submitted[0][1].answers.q0, '前端、后端、测试集');
});

test('Antigravity follow-up runs immediately when idle, queues when Desktop App is busy, and protects uncertain drops', async () => {
  const fIdle = fixture();
  await fIdle.scope.sendFollowup(fIdle.item);
  assert.equal(fIdle.status(), '已送达');

  const fBusy = fixture({status: 'running'});
  fBusy.post({ok: true, client_request_id: 'req-agy-1', queued: true});
  fBusy.get({status: 'waiting_session', client_request_id: 'req-agy-1'});
  await fBusy.scope.sendFollowup(fBusy.item);
  assert.equal(fBusy.status(), '已排队');
  fBusy.get({status: 'running', client_request_id: 'req-agy-1'});
  await fBusy.scope.refreshFollowup();
  assert.equal(fBusy.status(), '已送达');

  const fFail = fixture();
  await fFail.scope.sendFollowup(fFail.item);
  fFail.get({status: 'failed', client_request_id: 'req-agy-1', error: 'antigravity CLI 异常退出（code 1）'});
  await fFail.scope.refreshFollowup();
  assert.equal(fFail.status(), '发送失败：antigravity CLI 异常退出（code 1）');
  assert.equal(fFail.retries().length, 1);

  const fStop = fixture();
  await fStop.scope.sendFollowup(fStop.item);
  fStop.get({status: 'failed', stopped: true, client_request_id: 'req-agy-1', error: '已停止'});
  await fStop.scope.refreshFollowup();
  assert.equal(fStop.status(), '已停止');
  assert.equal(fStop.retries().length, 0);

  const f2 = fixture();
  f2.post(Error('连接中断'));
  await f2.scope.sendFollowup(f2.item);
  assert.match(f2.status(), /待核对/);
  assert.match(f2.status(), /Antigravity.*核对原会话/);
  assert.equal(f2.retries().length, 0);
  await f2.scope.sendFollowup(f2.item);
  assert.equal(f2.posts(), 1);
});

test('running Antigravity session offers Stop until text is typed', () => {
  const f = fixture({status: 'running'});
  const action = node('button');
  f.scope.renderClaudeComposer(f.task, action);
  assert.equal(action.dataset.mode, 'interrupt');
  assert.equal(action.textContent, '停止');
  assert.match(action.title, /Antigravity/);

  f.controls.get('prompt').value = '补充说明';
  f.scope.renderClaudeComposer(f.task, action);
  assert.equal(action.dataset.mode, 'send');
  assert.equal(action.textContent, '发送');
});

test('New task modal and header card include Antigravity host icon and remaining quota row', async () => {
  assert.match(html, /data-host="antigravity"[^>]*>Antigravity<\/button>/);
  assert.match(html, /id="antigravity-quota"/);
  assert.match(html, /data-host="antigravity">Antigravity 剩余/);
  assert.doesNotMatch(html.slice(html.indexOf('antigravity:\'<svg'), html.indexOf('antigravity:\'<svg') + 240), /8 2\.6C8\.5/, 'fallback SVG must be Antigravity arch, not 4-point Gemini star');

  const container = node('div');
  let reply = {windows: [], sampledAt: null, authRequired: true};
  const qScope = {
    Date, Math, Number, Object, setTimeout() {},
    numberFormat: new Intl.NumberFormat('zh-CN'),
    $: id => id === 'antigravity-quota-windows' ? container : node('div'),
    document: {createElement: tag => { const el = node(tag); el.style = {}; return el; }},
    fetch: async () => ({ok: true, text: async () => JSON.stringify(reply)}),
  };
  vm.createContext(qScope);
  vm.runInContext([
    section('  function quotaWindowName(', '  async function loadModels('),
    section('  async function readJson(', '  function newDraftId('),
  ].join('\n'), qScope);
  await qScope.loadAntigravityUsage();
  assert.match(container.children[0].textContent, /终端运行 agy 登录后显示/);
  assert.equal(container.children[1].textContent, '点此同步');

  reply = {
    planTier: 'Pro', sampledAt: Date.now() / 1000 - 120,
    windows: [
      {windowDurationMins: 300, remainingPercent: 82, resetsAt: Date.now() / 1000 + 7200},
      {windowDurationMins: 10080, remainingPercent: 94, resetsAt: Date.now() / 1000 + 200000},
    ],
  };
  await qScope.loadAntigravityUsage();
  assert.equal(container.children.length, 3);
  assert.equal(container.children[0].children[0], '5 小时 ');
  assert.equal(container.children[0].children[1].textContent, '82%');
  assert.equal(container.children[1].children[0], '7 天 ');
  assert.equal(container.children[1].children[1].textContent, '94%');
  assert.match(container.children[2].textContent, /更新于 2 分钟前/);
});
