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
  const el = {
    tag,
    type: '',
    name: '',
    value: '',
    className: '',
    textContent: '',
    hidden: false,
    disabled: false,
    checked: false,
    dataset: {},
    children: [],
    listeners: new Map(),
    classList: {
      classes: new Set(),
      add(c) { this.classes.add(c); },
      remove(c) { this.classes.delete(c); },
      toggle(c, on) { if (on === undefined ? !this.classes.has(c) : on) this.classes.add(c); else this.classes.delete(c); },
    },
    append(...kids) { this.children.push(...kids); },
    replaceChildren(...kids) { this.children = kids; },
    addEventListener(type, fn) { this.listeners.set(type, fn); },
    setAttribute() {},
    querySelectorAll() { return []; },
    click() {
      this.clicked = (this.clicked || 0) + 1;
      const fn = this.listeners.get('click');
      if (fn) fn();
    },
  };
  return el;
}

function walk(root, out = []) {
  if (!root || typeof root !== 'object') return out;
  out.push(root);
  for (const child of root.children || []) walk(child, out);
  return out;
}

function createQuestionFixture({openAppHidden = true, groups = [], taskValues = {}} = {}) {
  const controls = new Map();
  const $ = id => {
    if (!controls.has(id)) controls.set(id, makeNode('div'));
    return controls.get(id);
  };
  $('open-app').hidden = openAppHidden;
  const task = {
    session_id: 'agy-desktop-q-1',
    provider: 'antigravity',
    status: 'running',
    desktop_awaiting_question: true,
    ...taskValues,
  };
  const scope = {
    selected: task.session_id,
    tasks: [task],
    followup: null,
    antigravityStatus: {transport_mode: 'app', sidecar_connected: true},
    questionGroups: groups,
    questionSignature: '',
    questionConnected: true,
    questionDrafts: new Map(),
    questionSends: new Map(),
    $,
    document: {createElement: makeNode},
    renderComposer() {},
    newRequestId: () => 'req-ui-test',
    readJson: async r => JSON.parse(await r.text()),
    async refreshQuestions() {},
    async refreshMessages() {},
    async fetch() { throw new Error('desktop_only must not submit'); },
  };
  const code = [
    section('  function providerName(', '  // Running:'),
    section('  function antigravityUsesCli(', '  function renderAntigravityTransportControl('),
    section('  function isStaleFollowup(', '  function claudeStateText('),
    section('  function renderQuestions(', '  async function refreshQuestions('),
  ].join('\n');
  vm.createContext(scope);
  vm.runInContext(code, scope);
  return {scope, controls, task, $};
}

test('renderQuestions renders desktop_only question cards read-only with notice and conditional open-app button', () => {
  const desktopGroups = [{
    kind: 'antigravity',
    id: 'desktop-699',
    turn_id: 'desktop-699',
    desktop_only: true,
    questions: [
      {
        id: 'q0',
        question: '检测到当前远端为私有仓库，希望把安装包上传到哪里？',
        multi: false,
        options: [
          {label: '(Recommended) 上传到现有私有仓库 Pre-release', description: '测试机需登录下载'},
          {label: '新建公开仓库仅发 Release', description: ''},
        ],
      },
      {
        id: 'q1',
        question: '是否推送源码？（可多选）',
        multi: true,
        options: [{label: '仅安装包'}, {label: '同时推送分支'}],
      },
    ],
  }];

  // Case 1: Antigravity (open-app hidden)
  const fHidden = createQuestionFixture({openAppHidden: true, groups: desktopGroups});
  fHidden.scope.renderQuestions();
  assert.equal(fHidden.$('question-panel').hidden, false);
  assert.equal(fHidden.$('question-title').textContent, 'Antigravity 正在桌面端等待你的回答');
  assert.equal(fHidden.scope.antigravityStateText(fHidden.task), 'Antigravity 正在桌面端等待你回答提问。');

  const nodes1 = walk(fHidden.$('question-forms'));
  const legends1 = nodes1.filter(n => n.tag === 'legend').map(n => n.textContent);
  assert.deepEqual(legends1, [
    '检测到当前远端为私有仓库，希望把安装包上传到哪里？',
    '是否推送源码？（可多选）',
  ]);
  const inputs1 = nodes1.filter(n => n.tag === 'input');
  assert.equal(inputs1.length, 4);
  for (const inp of inputs1) assert.equal(inp.disabled, true);
  assert.equal(nodes1.filter(n => n.tag === 'textarea').length, 0, 'custom answer box must be hidden for desktop_only');
  assert.equal(nodes1.filter(n => n.tag === 'button' && n.type === 'submit').length, 0, 'must not render submit button');
  assert.equal(nodes1.filter(n => n.tag === 'button').length, 0, 'open button hidden when #open-app is hidden');
  const notices1 = nodes1.filter(n => n.className === 'question-notice').map(n => n.textContent);
  assert.ok(notices1.includes('该提问已进入 Antigravity 桌面端原窗口等待点击确认；在桌面端选择后看板会自动同步继续。'));

  // Case 2: open-app visible -> renders button that clicks #open-app
  const fVisible = createQuestionFixture({openAppHidden: false, groups: desktopGroups});
  fVisible.scope.renderQuestions();
  const nodes2 = walk(fVisible.$('question-forms'));
  const openButtons = nodes2.filter(n => n.tag === 'button' && n.type === 'button' && n.className === 'question-submit');
  assert.equal(openButtons.length, 1);
  assert.equal(openButtons[0].textContent, '在 Antigravity 中打开并作答');
  openButtons[0].click();
  assert.equal(fVisible.$('open-app').clicked, 1);
});

test('renderComposer preserves desktop-only question title instead of overwriting it', () => {
  const desktopGroups = [{
    kind: 'antigravity',
    id: 'desktop-699',
    turn_id: 'desktop-699',
    desktop_only: true,
    questions: [{id: 'q0', question: '确认？', multi: false, options: [{label: '确认'}]}],
  }];
  const task = {session_id: 'agy-desktop-q-1', provider: 'antigravity', status: 'running', desktop_awaiting_question: true};
  const controls = new Map();
  const $ = id => {
    if (!controls.has(id)) controls.set(id, makeNode('div'));
    return controls.get(id);
  };
  const scope = {
    selected: task.session_id,
    tasks: [task],
    draft: null,
    quote: null,
    followup: null,
    busy: false,
    interruptBusy: false,
    pendingPhotos: [],
    interruptNotice: '',
    chosenModel: '',
    chosenEffort: '',
    settingsSignature: '',
    modelCatalog: [],
    antigravityStatus: {transport_mode: 'app', sidecar_connected: true},
    transportSwitching: false,
    confirmationBySession: new Map(),
    questionGroups: desktopGroups,
    questionSignature: '',
    questionConnected: true,
    questionDrafts: new Map(),
    questionSends: new Map(),
    location: {hostname: '127.0.0.1'},
    Option: function(text, value) { this.text = text; this.value = value; },
    document: {createElement: makeNode, createTextNode: t => ({tag: '#text', textContent: t})},
    hostIcon: () => makeNode('icon'),
    $,
  };
  const code = [
    section('  const CLAUDE_MODELS=', '  $(\'model-select\').addEventListener('),
    section('  function providerName(', '  // Running:'),
    section('  function claudeSettings(', '  function applyCachedConversation('),
    section('  function renderQuestions(', '  async function refreshQuestions('),
    section('  let approvalAttempt=null;', '  async function decide('),
  ].join('\n');
  vm.createContext(scope);
  vm.runInContext(code, scope);

  scope.renderQuestions();
  assert.equal($('question-title').textContent, 'Antigravity 正在桌面端等待你的回答');
  // Calling renderComposer again (as refreshOnce/showTask does) must NOT overwrite the desktop-only title
  scope.renderComposer(task);
  assert.equal($('question-title').textContent, 'Antigravity 正在桌面端等待你的回答');
});

test('approval banner CSS is scoped to div.approval so span#detail-status.status.approval stays a compact inline pill', () => {
  const style = section('<style>', '</style>');
  assert.ok(style.includes('div.approval{'), 'approval banner rule must be scoped to div.approval{');
  assert.doesNotMatch(style, /(?:^|[\s,}])\.approval\s*\{/m, 'must not contain a bare .approval{ rule that collides with span.status.approval');
  assert.doesNotMatch(style, /(?:^|[\s,}])\.approval\s+button\b/m, 'must not contain bare .approval button rules');
  assert.match(
    style,
    /\.status\.approval\{[^}]*display:inline-flex[^}]*padding:1px 6px[^}]*border-radius:4px[^}]*font-size:11px/,
    '.status.approval must be styled as a compact inline pill',
  );
  assert.match(html, /<span class="status" id="detail-status"><\/span>/);
  assert.match(html, /<div class="approval" id="approval"/);
  assert.match(html, /<div class="approval" id="confirmation-review"/);
});

function createInteractiveQuestionFixture({provider = 'antigravity', groups = [], taskValues = {}} = {}) {
  const controls = new Map();
  const docListeners = new Map();
  const $ = id => {
    if (!controls.has(id)) {
      const el = makeNode('div');
      if (id === 'lightbox' || id === 'open-app') el.hidden = true;
      controls.set(id, el);
    }
    return controls.get(id);
  };
  const task = {
    session_id: `${provider}-q-session-1`,
    provider,
    status: 'running',
    ...taskValues,
  };
  const scope = {
    selected: task.session_id,
    tasks: [task],
    draft: null,
    quote: null,
    followup: null,
    busy: false,
    interruptBusy: false,
    pendingPhotos: [],
    interruptNotice: '',
    chosenModel: '',
    chosenEffort: '',
    settingsSignature: '',
    modelCatalog: [],
    antigravityStatus: {transport_mode: 'app', sidecar_connected: true},
    transportSwitching: false,
    confirmationBySession: new Map(),
    questionGroups: groups,
    questionSignature: '',
    questionConnected: true,
    questionDrafts: new Map(),
    questionSends: new Map(),
    filePreviewOpen: false,
    detailMoreOpen: false,
    location: {hostname: '127.0.0.1'},
    Option: function(text, value) { this.text = text; this.value = value; },
    document: {
      createElement(tag) {
        const el = makeNode(tag);
        el.querySelectorAll = selector => {
          if (selector === 'input[type=radio]') {
            return walk(el).filter(n => n.tag === 'input' && n.type === 'radio');
          }
          return [];
        };
        return el;
      },
      createTextNode: t => ({tag: '#text', textContent: t}),
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      },
    },
    hostIcon: () => makeNode('icon'),
    newRequestId: () => 'req-ui-dismiss',
    readJson: async r => JSON.parse(await r.text()),
    async refreshQuestions() {},
    async refreshMessages() {},
    async fetch() { return {ok: true, text: async () => '{"ok":true,"notice":"已提交"}'}; },
    $,
  };
  const code = [
    section('  const CLAUDE_MODELS=', "  $('model-select').addEventListener("),
    section('  function providerName(', '  // Running:'),
    section('  function claudeSettings(', '  function applyCachedConversation('),
    section('  function renderQuestions(', '  async function refreshQuestions('),
    section('  let approvalAttempt=null;', '  async function decide('),
    section("  $('question-close')?.addEventListener(", '  // Two-level mobile navigation stack:'),
  ].join('\n');
  vm.createContext(scope);
  vm.runInContext(code, scope);
  return {scope, controls, task, docListeners, $};
}

test('dismissing question panel via #question-close hides panel, reveals #reopen-question-btn with count, updates composer state, and preserves drafts', () => {
  const groups = [{
    kind: 'antigravity',
    id: 'q-group-1',
    turn_id: 'q-group-1',
    questions: [
      {
        id: 'q0',
        question: '选择发布渠道？',
        multi: false,
        options: [{label: '正式版'}, {label: '灰度版'}],
      },
      {
        id: 'q1',
        question: '需要包含哪些产物？（可多选）',
        multi: true,
        options: [{label: '安装包'}, {label: '校验和'}],
      },
    ],
  }];

  const f = createInteractiveQuestionFixture({provider: 'antigravity', groups});
  f.scope.renderQuestions();
  assert.equal(f.$('question-panel').hidden, false);
  assert.equal(f.$('reopen-question-btn').hidden, true);
  assert.equal(f.$('followup-state').textContent, 'Antigravity 正在等待回答，请在问题框中选择或填写。');

  // Fill radio selection on q0, checkbox + custom text on q1
  const nodes = walk(f.$('question-forms'));
  const radios = nodes.filter(n => n.tag === 'input' && n.type === 'radio');
  const checkboxes = nodes.filter(n => n.tag === 'input' && n.type === 'checkbox');
  const textareas = nodes.filter(n => n.tag === 'textarea');
  assert.equal(radios.length, 2);
  assert.equal(checkboxes.length, 2);
  assert.equal(textareas.length, 2);

  radios[1].checked = true;
  radios[1].listeners.get('change')();
  checkboxes[0].checked = true;
  checkboxes[0].listeners.get('change')();
  textareas[1].value = '附带更新日志';
  textareas[1].listeners.get('input')();

  // Click #question-close
  f.$('question-close').click();
  assert.equal(f.$('question-panel').hidden, true);
  assert.equal(f.$('reopen-question-btn').hidden, false);
  assert.equal(f.$('reopen-question-btn').textContent, '展开待回答问题 (2)');
  assert.equal(f.$('followup-state').textContent, '已收起待回答问题卡片，可点击右侧重新展开作答。');
  assert.equal(f.scope.isQuestionDismissed(), true);

  // Drafts preserved in questionDrafts
  const keyPrefix = `${f.task.session_id}:q-group-1:`;
  assert.equal(f.scope.questionDrafts.get(keyPrefix + 'q0').option, '灰度版');
  assert.deepEqual(Array.from(f.scope.questionDrafts.get(keyPrefix + 'q1').options), ['安装包']);
  assert.equal(f.scope.questionDrafts.get(keyPrefix + 'q1').custom, '附带更新日志');

  // Verify Claude and Codex dismissed state text as well
  for (const provider of ['claude', 'codex']) {
    const fc = createInteractiveQuestionFixture({
      provider,
      groups: [{
        kind: provider,
        id: 'q-single',
        turn_id: 'q-single',
        questions: [{id: 'q0', question: '继续？', multi: false, options: [{label: '是'}]}],
      }],
    });
    fc.scope.renderQuestions();
    assert.match(fc.$('followup-state').textContent, /请在问题框中选择或填写/);
    fc.$('question-close').click();
    assert.equal(fc.$('question-panel').hidden, true);
    assert.equal(fc.$('reopen-question-btn').hidden, false);
    assert.equal(fc.$('reopen-question-btn').textContent, '展开待回答问题');
    assert.equal(fc.$('followup-state').textContent, '已收起待回答问题卡片，可点击右侧重新展开作答。');
  }
});

test('reopening question panel via #reopen-question-btn or #detail-status restores drafts and Escape dismisses open panel', () => {
  const groups = [{
    kind: 'antigravity',
    id: 'q-group-restore',
    turn_id: 'q-group-restore',
    questions: [
      {id: 'q0', question: '选择方案？', multi: false, options: [{label: '方案 A'}, {label: '方案 B'}]},
      {id: 'q1', question: '补充项？', multi: true, options: [{label: '文档'}, {label: '测试'}]},
    ],
  }];

  const f = createInteractiveQuestionFixture({provider: 'antigravity', groups});
  f.scope.renderQuestions();

  let nodes = walk(f.$('question-forms'));
  const radioB = nodes.filter(n => n.tag === 'input' && n.type === 'radio')[1];
  const cbTest = nodes.filter(n => n.tag === 'input' && n.type === 'checkbox')[1];
  const custom1 = nodes.filter(n => n.tag === 'textarea')[1];
  radioB.checked = true;
  radioB.listeners.get('change')();
  cbTest.checked = true;
  cbTest.listeners.get('change')();
  custom1.value = '保留自定义回答';
  custom1.listeners.get('input')();

  // Dismiss via Escape key
  let prevented = false;
  for (const fn of f.docListeners.get('keydown') || []) {
    fn({key: 'Escape', preventDefault() { prevented = true; }});
  }
  assert.equal(prevented, true);
  assert.equal(f.$('question-panel').hidden, true);
  assert.equal(f.$('reopen-question-btn').hidden, false);

  // Reopen via #reopen-question-btn
  f.$('reopen-question-btn').click();
  assert.equal(f.$('question-panel').hidden, false);
  assert.equal(f.$('reopen-question-btn').hidden, true);
  assert.equal(f.$('followup-state').textContent, 'Antigravity 正在等待回答，请在问题框中选择或填写。');

  // Verify restored form controls reflect saved drafts
  nodes = walk(f.$('question-forms'));
  const restoredRadios = nodes.filter(n => n.tag === 'input' && n.type === 'radio');
  const restoredCheckboxes = nodes.filter(n => n.tag === 'input' && n.type === 'checkbox');
  const restoredTextareas = nodes.filter(n => n.tag === 'textarea');
  assert.equal(restoredRadios[0].checked, false);
  assert.equal(restoredRadios[1].checked, true);
  assert.equal(restoredCheckboxes[0].checked, false);
  assert.equal(restoredCheckboxes[1].checked, true);
  assert.equal(restoredTextareas[1].value, '保留自定义回答');

  // Dismiss again and reopen via #detail-status pill click
  f.$('question-close').click();
  assert.equal(f.$('question-panel').hidden, true);
  f.$('detail-status').click();
  assert.equal(f.$('question-panel').hidden, false);
  assert.equal(f.$('reopen-question-btn').hidden, true);
});

test('a newly arriving question group ID automatically reopens a previously dismissed question panel', () => {
  const f = createInteractiveQuestionFixture({
    provider: 'antigravity',
    groups: [{
      kind: 'antigravity',
      id: 'q-turn-1',
      turn_id: 'q-turn-1',
      questions: [{id: 'q0', question: '旧问题？', multi: false, options: [{label: 'A'}]}],
    }],
  });
  f.scope.renderQuestions();
  f.$('question-close').click();
  assert.equal(f.$('question-panel').hidden, true);
  assert.equal(f.$('reopen-question-btn').hidden, false);

  // Same group ID stays dismissed on refresh re-render
  f.scope.renderQuestions();
  assert.equal(f.$('question-panel').hidden, true);
  assert.equal(f.$('reopen-question-btn').hidden, false);

  // New question group ID arrives -> panel automatically opens again
  f.scope.questionGroups = [{
    kind: 'antigravity',
    id: 'q-turn-2',
    turn_id: 'q-turn-2',
    questions: [{id: 'q0', question: '新问题？', multi: false, options: [{label: 'B'}]}],
  }];
  f.scope.renderQuestions();
  assert.equal(f.$('question-panel').hidden, false);
  assert.equal(f.$('reopen-question-btn').hidden, true);
  assert.equal(f.$('followup-state').textContent, 'Antigravity 正在等待回答，请在问题框中选择或填写。');

  // Clearing questionGroups hides both panel and reopen button and clears dismissed state
  f.$('question-close').click();
  assert.equal(f.$('reopen-question-btn').hidden, false);
  f.scope.questionGroups = [];
  f.scope.renderQuestions();
  assert.equal(f.$('question-panel').hidden, true);
  assert.equal(f.$('reopen-question-btn').hidden, true);
});

test('question panel markup and CSS provide sticky header, close button, scrolling body, and reopen pill', () => {
  const style = section('<style>', '</style>');
  assert.ok(style.includes('.question-panel[hidden]{display:none!important}'), 'must hide flex question-panel when [hidden]');
  assert.ok(style.includes('.question-head{'), 'must define .question-head');
  assert.ok(style.includes('.question-close{'), 'must define .question-close');
  assert.ok(style.includes('.question-body{'), 'must define .question-body');
  assert.ok(style.includes('.reopen-question-btn{'), 'must define .reopen-question-btn');
  assert.ok(
    style.includes('.composer-toolbar:has(.relay-state.connected):has(.followup-state:empty):has(.reopen-question-btn[hidden]){display:none}'),
    'composer-toolbar must stay visible when #reopen-question-btn is shown',
  );
  assert.match(style, /\.status\.approval\{[^}]*cursor:pointer/, '.status.approval must have cursor:pointer');

  assert.match(
    html,
    /<section class="question-panel" id="question-panel" hidden aria-label="等待回答的问题"><div class="question-head"><h3 id="question-title">[^<]+<\/h3><button class="question-close" id="question-close" type="button"[^>]*>×<\/button><\/div><div class="question-body"><div id="question-forms"><\/div><div id="question-notice" class="question-notice" role="status"><\/div><\/div><\/section>/,
  );
  assert.match(
    html,
    /<div class="composer-toolbar" id="composer-toolbar">[\s\S]*?<div class="followup-state" id="followup-state" role="status"><\/div><button class="reopen-question-btn" id="reopen-question-btn" type="button" hidden>展开待回答问题<\/button><\/div>/,
  );
});

test('renderQuestions renders desktop_only question cards interactively when can_continue_from_board is true', async () => {
  const posted = [];
  const groups = [{
    kind: 'antigravity',
    id: 'desktop-699',
    turn_id: 'desktop-699',
    desktop_only: true,
    can_continue_from_board: true,
    questions: [
      {
        id: 'q0',
        question: '选择哪个方案？',
        multi: false,
        options: [{label: '方案 A'}, {label: '方案 B'}],
      },
    ],
  }];
  const f = createInteractiveQuestionFixture({
    provider: 'antigravity',
    groups,
    taskValues: {desktop_awaiting_question: true},
  });
  f.scope.fetch = async (url, opts) => {
    posted.push({url, body: JSON.parse(opts.body)});
    return {ok: true, text: async () => JSON.stringify({ok: true, resolved: true, notice: '答案已提交，已自动继承上下文继续执行'})};
  };
  f.scope.renderQuestions();

  assert.equal(f.$('question-title').textContent, 'Antigravity 正在等待你的回答');
  assert.equal(f.scope.antigravityStateText(f.task), 'Antigravity 正在等待回答，请在问题框中选择或填写。');
  const nodes = walk(f.$('question-forms'));
  const radios = nodes.filter(n => n.tag === 'input' && n.type === 'radio');
  assert.equal(radios.length, 2);
  for (const r of radios) assert.equal(r.disabled, false);
  const textareas = nodes.filter(n => n.tag === 'textarea');
  assert.equal(textareas.length, 1);
  const submits = nodes.filter(n => n.tag === 'button' && n.type === 'submit');
  assert.equal(submits.length, 1);
  assert.equal(submits[0].textContent, '提交答案并继续');
  const notices = nodes.filter(n => n.className === 'question-notice').map(n => n.textContent);
  assert.ok(notices.includes('提交后看板会自动继承上下文在当前会话继续执行'));

  radios[0].checked = true;
  radios[0].listeners.get('change')();
  const form = nodes.find(n => n.tag === 'form');
  await form.listeners.get('submit')({preventDefault() {}});
  assert.equal(posted.length, 1);
  assert.equal(posted[0].url, `/api/sessions/${f.task.session_id}/questions`);
  assert.equal(posted[0].body.question_id, 'desktop-699');
  assert.deepEqual(posted[0].body.answers, {q0: '方案 A'});
});
