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

function fixture(provider = 'claude', taskValues = {}) {
  const controls = new Map();
  const task = {
    session_id: 'session-1',
    native_session_id: '2b3c4d5e-0000-4000-8000-0000000000bb',
    provider,
    status: 'completed',
    model: provider === 'claude' ? 'claude-sonnet-4-6' : 'gpt-5',
    resume_command: provider === 'claude' ? 'cd /work/demo && claude --resume 2b3c4d5e-0000-4000-8000-0000000000bb'
      : provider === 'codex' ? 'cd /work/demo && codex resume session-1' : null,
    ...taskValues,
  };
  let getState = {status: 'running', client_request_id: 'req-1'};
  let postResult = {ok: true, client_request_id: 'req-1', queued: false};
  let posts = 0;
  const postedBodies = [];
  const scope = {
    AbortController, setTimeout, clearTimeout, Option: FakeOption,
    location: {hostname: '127.0.0.1'},
    boardBase: '', selected: 'session-1', draft: null, quote: null,
    tasks: [task], followup: null, busy: false, interruptBusy: false, pendingPhotos: [],
    interruptNotice: '', chosenModel: '', chosenEffort: '', settingsSignature: '',
    modelCatalog: [{id: 'gpt-5', name: 'GPT-5', efforts: ['medium', 'high'], default_effort: 'high'}],
    confirmationBySession: new Map(), optimisticBySession: new Map(), questionGroups: [],
    document: {
      createElement: node,
      createTextNode: text => ({tag: '#text', textContent: text}),
    },
    hostIcon: () => node('icon'),
    $: id => {if (!controls.has(id)) controls.set(id, node('control')); return controls.get(id);},
    renderConversation() {}, showTask() {},
    fetch: async (url, options = {}) => {
      assert.equal(url, '/api/sessions/session-1/followup');
      if (options.method === 'POST') {
        posts++;
        if (options.body) postedBodies.push(JSON.parse(options.body));
        if (postResult instanceof Error) throw postResult;
        return {ok: postResult.httpOk !== false, json: async () => postResult, text: async () => JSON.stringify(postResult)};
      }
      return {ok: true, json: async () => ({followup: getState}), text: async () => JSON.stringify({followup: getState})};
    },
  };
  vm.createContext(scope);
  vm.runInContext(code, scope);
  const item = {sessionId: 'session-1', requestId: 'req-1', text: '继续', photos: [],
    imageIds: [], state: 'pending', error: '', baselineCount: 0};
  scope.optimisticItems('session-1').push(item);
  const bubble = () => scope.optimisticNode(item);
  return {
    scope, item, task, controls, bubble, posts: () => posts, postedBodies,
    status: () => bubble().children[0].children[1].textContent,
    retries: () => bubble().children[0].children.filter(child => child.tag === 'button' && child.className === 'retry-button'),
    get: state => {getState = state;}, post: result => {postResult = result;},
  };
}

test('the sidebar and details show pending approval until the session resumes', () => {
  const f = fixture('claude', {status: 'running', needs_approval: true, updated_at: 1});
  Object.assign(f.scope, {boardPath: path => path, dateTime: new Intl.DateTimeFormat(), usageText: () => '', renderComposer() {}});
  vm.runInContext([
    section('  // Running:', '  const listModeKey='),
    section('  function showTask(', '  function claudeSettings('),
  ].join('\n'), f.scope);
  const state = () => {
    f.scope.showTask();
    return [f.scope.taskRow(f.task).children[1].children[1].textContent, f.controls.get('detail-status').textContent];
  };
  assert.deepEqual(state(), ['待审批', '待审批']);
  f.task.needs_approval = false;
  assert.deepEqual(state(), ['正在执行', '正在执行']);
});

test('an idle Claude submission starts CLI execution immediately without passive waiting', async () => {
  const f = fixture();
  await f.scope.sendFollowup(f.item);
  assert.equal(f.status(), '已送达');
  for (const status of ['running', 'completed']) {
    f.get({status, client_request_id: 'req-1'});
    await f.scope.refreshFollowup();
    assert.equal(f.status(), '已送达');
  }
});

test('a Claude submission while Desktop App is busy queues and supports cancel before relay', async () => {
  const f = fixture('claude', {status: 'running'});
  f.post({ok: true, client_request_id: 'req-1', queued: true});
  f.get({status: 'waiting_session', client_request_id: 'req-1'});
  await f.scope.sendFollowup(f.item);
  assert.equal(f.status(), '已排队');

  f.post({ok: true, canceled: 'req-1'});
  f.get({status: 'canceled', client_request_id: 'req-1'});
  await f.scope.cancelQueued();
  assert.equal(f.status(), '已取消');
  assert.equal(f.retries().length, 0);
  const choices = f.scope.nextStepNode({ask: '继续？', actions: [{label: '继续'}]});
  assert.equal(choices.children[1].children[0].disabled, false);
});

test('a failed Claude CLI turn exposes error and retry with a fresh request ID, while manual stop shows stopped without retry', async () => {
  const f = fixture();
  await f.scope.sendFollowup(f.item);
  f.get({status: 'failed', client_request_id: 'req-1', error: 'claude CLI 异常退出（code 1）'});
  await f.scope.refreshFollowup();
  assert.equal(f.status(), '发送失败：claude CLI 异常退出（code 1）');
  assert.equal(f.retries().length, 1);

  f.post({ok: true, client_request_id: 'req-1_r', queued: false});
  f.get({status: 'running', client_request_id: 'req-1_r'});
  await f.scope.sendFollowup(f.item);
  assert.equal(f.posts(), 2);
  assert.notEqual(f.postedBodies[1].client_request_id, 'req-1');
  assert.equal(f.status(), '已送达');

  // Manual stop sets stopped: true -> 'canceled' state displaying '已停止' without retry
  f.get({status: 'failed', stopped: true, client_request_id: f.item.requestId, error: '这条追问已在看板上停止，没有执行完'});
  await f.scope.refreshFollowup();
  assert.equal(f.item.state, 'canceled');
  assert.equal(f.status(), '已停止');
  assert.equal(f.retries().length, 0);
  const choices = f.scope.nextStepNode({ask: '继续？', actions: [{label: '继续'}]});
  assert.equal(choices.children[1].children[0].disabled, false);
});

test('an uncertain Claude POST response keeps a verification state without retry', async () => {
  const f = fixture();
  f.post({ok: true, delivery_uncertain: true});
  f.get(null);
  await f.scope.sendFollowup(f.item);
  assert.match(f.status(), /待核对/);
  assert.match(f.status(), /Claude App.*核对原会话/);
  assert.equal(f.retries().length, 0);
});

test('a lost Claude POST response cannot invite a duplicate submission', async () => {
  const f = fixture();
  f.post(Error('连接中断'));
  await f.scope.sendFollowup(f.item);
  assert.match(f.status(), /待核对/);
  assert.match(f.status(), /Claude App.*核对原会话/);
  assert.equal(f.retries().length, 0);
  await f.scope.sendFollowup(f.item);
  assert.equal(f.posts(), 1);
});

test('a rejected Claude request still supports retry before it was accepted', async () => {
  const f = fixture();
  f.post({httpOk: false, error: '暂时无法提交'});
  await f.scope.sendFollowup(f.item);
  assert.match(f.status(), /发送失败/);
  assert.equal(f.retries().length, 1);
});

test('Codex and TRAE keep their existing optimistic synchronization label, and Codex queues when busy', async () => {
  for (const provider of ['codex', 'trae']) {
    const f = fixture(provider);
    await f.scope.sendFollowup(f.item);
    assert.equal(f.status(), '已发送 · 等待同步');
  }
  const fBusyCodex = fixture('codex', {status: 'running'});
  fBusyCodex.post({ok: true, client_request_id: 'req-1', queued: true});
  fBusyCodex.get({status: 'waiting_session', client_request_id: 'req-1'});
  await fBusyCodex.scope.sendFollowup(fBusyCodex.item);
  assert.equal(fBusyCodex.status(), '已排队');
});

test('Claude and Codex composers unlock follow-up model/effort pickers, hide passive offline banners, and copy terminal resume commands', () => {
  const fClaude = fixture('claude');
  fClaude.scope.renderComposer(fClaude.task);
  assert.equal(fClaude.controls.get('relay-state').textContent, 'Claude · Turbo CLI 就绪');
  assert.equal(fClaude.controls.get('settings-toggle').disabled, false);
  assert.equal(fClaude.controls.get('model-select').disabled, false);
  assert.equal(fClaude.controls.get('effort-select').disabled, false);
  assert.ok(fClaude.controls.get('model-select').children.some(opt => opt.value === 'opus'));
  assert.ok(fClaude.controls.get('effort-select').children.some(opt => opt.value === 'xhigh'));
  assert.equal(fClaude.controls.get('copy-screen').hidden, false);
  assert.match(fClaude.controls.get('copy-screen').dataset.cmd, /claude --resume 2b3c4d5e/);
  assert.equal(fClaude.scope.claudeStateText(fClaude.task), '');

  const fCodex = fixture('codex');
  fCodex.scope.renderComposer(fCodex.task);
  assert.equal(fCodex.controls.get('relay-state').textContent, 'Codex · Turbo CLI 就绪');
  assert.equal(fCodex.controls.get('settings-toggle').disabled, false);
  assert.equal(fCodex.controls.get('copy-screen').hidden, false);
  assert.match(fCodex.controls.get('copy-screen').dataset.cmd, /codex resume session-1/);
});

test('model/effort stay adjustable while a Claude CLI turn runs or a follow-up is queued, for the next message', () => {
  for (const status of ['running', 'waiting_session']) {
    const f = fixture('claude', {status: 'running'});
    f.scope.followup = {status, client_request_id: 'req-1'};
    f.scope.renderComposer(f.task);
    assert.equal(f.controls.get('settings-toggle').disabled, false);
    assert.equal(f.controls.get('model-select').disabled, false);
    assert.equal(f.controls.get('effort-select').disabled, false);
    assert.match(f.controls.get('settings-toggle').title, /下一条消息/);
  }
  const fConfirm = fixture('claude');
  fConfirm.scope.followup = {status: 'completed', confirmation_pending: true};
  fConfirm.scope.renderComposer(fConfirm.task);
  assert.equal(fConfirm.controls.get('settings-toggle').disabled, true);
});

test('the Claude picker names the effort level the session actually runs at instead of "默认深度"', () => {
  const f = fixture('claude', {model: 'claude-opus-5-5', effort: 'medium'});
  f.scope.renderComposer(f.task);
  assert.equal(f.controls.get('settings-summary').textContent, 'Opus 5.5 · 中');
  assert.equal(f.controls.get('effort-select').children[0].text, '沿用当前 · 中');
  const unknown = fixture('claude', {model: 'claude-opus-5-5'});
  unknown.scope.renderComposer(unknown.task);
  assert.doesNotMatch(unknown.controls.get('settings-summary').textContent, /默认深度/);
});

test('synthetic model placeholders never leak into model pill or inherit option, and shorthand aliases format cleanly', () => {
  const synth = fixture('claude', {model: '<synthetic>', effort: 'max'});
  synth.scope.renderComposer(synth.task);
  assert.equal(synth.controls.get('settings-summary').textContent, '默认模型 · 最大');
  assert.equal(synth.controls.get('model-select').children[0].text, '沿用当前');

  const fableAlias = fixture('claude', {model: 'fable', effort: 'max'});
  fableAlias.scope.renderComposer(fableAlias.task);
  assert.equal(fableAlias.controls.get('settings-summary').textContent, 'Fable · 最大');
  assert.equal(fableAlias.controls.get('model-select').children[0].text, '沿用当前 · Fable');

  const fableFull = fixture('claude', {model: 'claude-fable-5-2', effort: 'max'});
  fableFull.scope.renderComposer(fableFull.task);
  assert.equal(fableFull.controls.get('settings-summary').textContent, 'Fable 5.2 · 最大');
  assert.equal(fableFull.controls.get('model-select').children[0].text, '沿用当前 · Fable 5.2');

  assert.equal(synth.scope.claudeModelName('<synthetic>'), '');
  assert.equal(synth.scope.claudeModelName('opus'), 'Opus');
  assert.equal(synth.scope.claudeModelName('claude-sonnet-4-5-20250929'), 'Sonnet 4.5');
  assert.equal(synth.scope.antigravityModelName('<synthetic>'), '');
  assert.equal(synth.scope.antigravityModelName('unknown'), '');

  const agySynth = fixture('antigravity', {model: '<synthetic>', effort: 'max'});
  agySynth.scope.antigravityStatus = {transport_mode: 'cli', sidecar_connected: false};
  agySynth.scope.renderComposer(agySynth.task);
  assert.equal(agySynth.controls.get('settings-summary').textContent, '默认模型 · 最大');
  assert.equal(agySynth.controls.get('model-select').children[0].text, '沿用当前');

  const codexSynth = fixture('codex', {model: '<synthetic>', effort: 'high'});
  codexSynth.scope.renderComposer(codexSynth.task);
  assert.equal(codexSynth.controls.get('settings-summary').textContent, '任务模型 · high');
  assert.equal(codexSynth.controls.get('model-select').children[0].text, '沿用当前');
});

test('a running Claude or Codex session offers a stop button until something is typed', () => {
  for (const provider of ['claude', 'codex']) {
    const f = fixture(provider, {status: 'running'});
    const action = node('button');
    f.scope.renderClaudeComposer(f.task, action);
    assert.equal(action.dataset.mode, 'interrupt');
    assert.equal(action.textContent, '停止');
    assert.equal(action.disabled, false);
    f.controls.get('prompt').value = '再加一个测试';
    f.scope.renderClaudeComposer(f.task, action);
    assert.equal(action.dataset.mode, 'send');
    assert.equal(action.textContent, '发送');
  }
});

test('a Claude stop already requested shows progress and cannot be clicked again', () => {
  const f = fixture('claude', {status: 'running', stop_requested: true});
  const action = node('button');
  f.scope.renderClaudeComposer(f.task, action);
  assert.equal(action.textContent, '正在停止…');
  assert.equal(action.disabled, true);
});

test('a new Claude question group starts with empty answers even when it reuses question IDs', async () => {
  const {scope} = fixture();
  const forms = node('div');
  const control = scope.$;
  const submissions = [];
  Object.assign(scope, {
    $: id => id === 'question-forms' ? forms : control(id),
    document: {createElement(tag) {
      const element = node(tag);
      element.listeners = new Map();
      element.addEventListener = (type, listener) => element.listeners.set(type, listener);
      element.querySelectorAll = () => element.children.filter(child => child.tag === 'label').map(label => label.children[0]);
      return element;
    }},
    questionSignature: '', questionConnected: true, questionDrafts: new Map(), questionSends: new Map(),
    renderComposer() {}, newRequestId: () => 'answer-request-1',
    async refreshQuestions() {}, async refreshMessages() {},
    async fetch(url, options) {
      submissions.push([url, JSON.parse(options.body)]);
      return {ok: true, text: async () => '{"ok":true,"notice":"收到"}'};
    },
  });
  vm.runInContext(section('  function renderQuestions(', '  async function refreshQuestions('), scope);
  const show = (id, first, second) => {
    scope.questionGroups = [{kind: 'claude', id, turn_id: id, questions: [
      {id: 'q0', question: first, options: [{label: '是'}]},
      {id: 'q1', question: second, options: [{label: '蓝色'}]},
    ]}];
    scope.renderQuestions();
  };
  const choice = () => forms.children[0].children[0].children[1].children[0];
  const custom = () => forms.children[0].children[1].children[2];
  show('ticket-1', '启用日志？', '用哪种颜色？');
  choice().listeners.get('change')();
  custom().value = '紫色';
  custom().listeners.get('input')();
  scope.questionConnected = false;
  scope.renderQuestions();
  assert.deepEqual([choice().checked, custom().value], [true, '紫色']);

  scope.questionConnected = true;
  show('ticket-2', '加入标题？', '标题写什么？');
  assert.deepEqual([choice().checked, custom().value], [false, '']);
  choice().listeners.get('change')();
  custom().value = '下一步';
  custom().listeners.get('input')();
  await forms.children[0].listeners.get('submit')({preventDefault() {}});
  assert.deepEqual(submissions, [['/api/sessions/session-1/questions', {
    question_id: 'ticket-2', turn_id: 'ticket-2', answers: {q0: '是', q1: '下一步'},
    client_request_id: 'answer-request-1',
  }]]);
});
