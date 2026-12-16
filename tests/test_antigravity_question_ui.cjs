'use strict';

const assert = require('node:assert/strict');
const vm = require('node:vm');
const {test} = require('node:test');
const {legacy, page} = require('./harness/frontend.cjs');

const html = page();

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
      toggle(c, on) {
        if (on === undefined ? !this.classes.has(c) : on) this.classes.add(c);
        else this.classes.delete(c);
      },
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
  const $ = (id) => {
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
    readJson: async (r) => JSON.parse(await r.text()),
    async refreshQuestions() {},
    async refreshMessages() {},
    async fetch() { throw new Error('desktop_only must not submit'); },
  };
  vm.createContext(scope);
  vm.runInContext(legacy('settings.js', 'hosts.js', 'composer.js', 'questions.js'), scope);
  scope.renderComposer = () => {};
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

  const fHidden = createQuestionFixture({openAppHidden: true, groups: desktopGroups});
  fHidden.scope.renderQuestions();
  assert.equal(fHidden.$('question-panel').hidden, false);
  assert.equal(fHidden.$('question-title').textContent, 'Antigravity 正在桌面端等待你的回答');
  assert.equal(fHidden.scope.antigravityStateText(fHidden.task), 'Antigravity 正在桌面端等待你回答提问。');

  const nodes1 = walk(fHidden.$('question-forms'));
  const legends1 = nodes1.filter((n) => n.tag === 'legend').map((n) => n.textContent);
  assert.deepEqual(legends1, [
    '检测到当前远端为私有仓库，希望把安装包上传到哪里？',
    '是否推送源码？（可多选）',
  ]);
  const inputs1 = nodes1.filter((n) => n.tag === 'input');
  assert.equal(inputs1.length, 4);
  for (const inp of inputs1) assert.equal(inp.disabled, true);
  assert.equal(nodes1.filter((n) => n.tag === 'textarea').length, 0);
  assert.equal(nodes1.filter((n) => n.tag === 'button' && n.type === 'submit').length, 0);
  assert.equal(nodes1.filter((n) => n.tag === 'button').length, 0);
  const notices1 = nodes1.filter((n) => n.className === 'question-notice').map((n) => n.textContent);
  assert.ok(notices1.includes('该提问已进入 Antigravity 桌面端原窗口等待点击确认；在桌面端选择后看板会自动同步继续。'));
  assert.equal(nodes1.some((n) => n.className.includes('question-app-location')), false);

  const fVisible = createQuestionFixture({openAppHidden: false, groups: desktopGroups});
  fVisible.scope.renderQuestions();
  const nodes2 = walk(fVisible.$('question-forms'));
  const openButtons = nodes2.filter((n) => n.tag === 'button' && n.type === 'button' && n.className === 'question-submit');
  assert.equal(openButtons.length, 1);
  assert.equal(openButtons[0].textContent, '在 Antigravity 中打开并作答');
  openButtons[0].click();
  assert.equal(fVisible.$('open-app').clicked, 1);
});

test('read-only desktop question renders App location as plain text', () => {
  const title = '<img src=x onerror=alert(1)>';
  const nativeId = '<b>native-id</b>';
  const f = createQuestionFixture({groups: [{
    kind: 'antigravity',
    id: 'desktop-699',
    desktop_only: true,
    can_continue_from_board: false,
    app_title: title,
    native_session_id: nativeId,
    app_archived: true,
    questions: [{id: 'q0', question: '继续？', options: [{label: '确认'}]}],
  }]});
  f.scope.renderQuestions();

  const nodes = walk(f.$('question-forms'));
  const location = nodes.find((n) => n.className.includes('question-app-location'));
  assert.ok(location);
  assert.deepEqual(walk(location).slice(1).map((n) => n.textContent), [
    `App 内标题：${title}`,
    `底层会话 ID：${nativeId}`,
    '该子会话此前已自动归档；若侧边栏未显示请先查看已归档列表，App 恢复在线后将自动取消隐藏。',
  ]);
  assert.ok(nodes.every((n) => n.innerHTML === undefined && n.tag !== 'img' && n.tag !== 'b'));
  assert.equal(nodes.find((n) => n.tag === 'input').disabled, true);
  assert.equal(nodes.some((n) => n.type === 'submit'), false);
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
  const $ = (id) => {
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
    document: {createElement: makeNode, createTextNode: (t) => ({tag: '#text', textContent: t})},
    hostIcon: () => makeNode('icon'),
    $,
  };
  vm.createContext(scope);
  vm.runInContext(legacy('settings.js', 'hosts.js', 'composer.js', 'questions.js', 'approval.js'), scope);

  scope.renderQuestions();
  assert.equal($('question-title').textContent, 'Antigravity 正在桌面端等待你的回答');
  scope.renderComposer(task);
  assert.equal($('question-title').textContent, 'Antigravity 正在桌面端等待你的回答');
});

test('approval banner CSS is scoped to div.approval so span#detail-status.status.approval stays a compact inline pill', () => {
  assert.ok(html.includes('div.approval{'));
  assert.doesNotMatch(html, /(?:^|[\s,}])\.approval\s*\{/m);
  assert.doesNotMatch(html, /(?:^|[\s,}])\.approval\s+button\b/m);
  assert.match(html, /\.status\.approval\{[^}]*display:inline-flex[^}]*padding:1px 6px[^}]*border-radius:4px[^}]*font-size:11px/);
  assert.match(html, /<span class="status" id="detail-status"><\/span>/);
  assert.match(html, /<div class="approval" id="approval"/);
  assert.match(html, /<div class="approval" id="confirmation-review"/);
});

function createInteractiveQuestionFixture({provider = 'antigravity', groups = [], taskValues = {}} = {}) {
  const controls = new Map();
  const docListeners = new Map();
  const $ = (id) => {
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
        el.querySelectorAll = (selector) => {
          if (selector === 'input[type=radio]') {
            return walk(el).filter((n) => n.tag === 'input' && n.type === 'radio');
          }
          return [];
        };
        return el;
      },
      createTextNode: (t) => ({tag: '#text', textContent: t}),
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      },
    },
    hostIcon: () => makeNode('icon'),
    newRequestId: () => 'req-ui-dismiss',
    readJson: async (r) => JSON.parse(await r.text()),
    async refreshQuestions() {},
    async refreshMessages() {},
    async fetch() { return {ok: true, text: async () => '{"ok":true,"notice":"已提交"}'}; },
    $,
  };
  vm.createContext(scope);
  vm.runInContext(legacy('settings.js', 'hosts.js', 'composer.js', 'questions.js', 'approval.js', 'overlays.js', 'overlay-bindings.js'), scope);
  return {scope, controls, task, docListeners, $};
}

test('dismissing question panel via #question-close hides panel, reveals #reopen-question-btn with count, updates composer state, and preserves drafts', () => {
  const groups = [{
    kind: 'antigravity',
    id: 'q-group-1',
    turn_id: 'q-group-1',
    questions: [
      {id: 'q0', question: '选择发布渠道？', multi: false, options: [{label: '正式版'}, {label: '灰度版'}]},
      {id: 'q1', question: '需要包含哪些产物？（可多选）', multi: true, options: [{label: '安装包'}, {label: '校验和'}]},
    ],
  }];

  const f = createInteractiveQuestionFixture({provider: 'antigravity', groups});
  f.scope.renderQuestions();
  assert.equal(f.$('question-panel').hidden, false);
  assert.equal(f.$('reopen-question-btn').hidden, true);
  assert.equal(f.$('followup-state').textContent, 'Antigravity 正在等待回答，请在问题框中选择或填写。');

  const nodes = walk(f.$('question-forms'));
  const radios = nodes.filter((n) => n.tag === 'input' && n.type === 'radio');
  const checkboxes = nodes.filter((n) => n.tag === 'input' && n.type === 'checkbox');
  const textareas = nodes.filter((n) => n.tag === 'textarea');

  radios[1].checked = true;
  radios[1].listeners.get('change')();
  checkboxes[0].checked = true;
  checkboxes[0].listeners.get('change')();
  textareas[1].value = '附带更新日志';
  textareas[1].listeners.get('input')();

  f.$('question-close').click();
  assert.equal(f.$('question-panel').hidden, true);
  assert.equal(f.$('reopen-question-btn').hidden, false);
  assert.equal(f.$('reopen-question-btn').dataset.mode, 'reopen');
  assert.equal(f.$('reopen-question-btn').textContent, '展开待回答问题 (2)');
  assert.equal(f.$('followup-state').textContent, '已收起待回答问题卡片，可点击右侧重新展开作答。');
  assert.equal(f.scope.isQuestionDismissed(), true);

  const keyPrefix = `${f.task.session_id}:q-group-1:`;
  assert.equal(f.scope.questionDrafts.get(keyPrefix + 'q0').option, '灰度版');
  assert.deepEqual(Array.from(f.scope.questionDrafts.get(keyPrefix + 'q1').options), ['安装包']);
  assert.equal(f.scope.questionDrafts.get(keyPrefix + 'q1').custom, '附带更新日志');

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
  const radioB = nodes.filter((n) => n.tag === 'input' && n.type === 'radio')[1];
  const cbTest = nodes.filter((n) => n.tag === 'input' && n.type === 'checkbox')[1];
  const custom1 = nodes.filter((n) => n.tag === 'textarea')[1];
  radioB.checked = true;
  radioB.listeners.get('change')();
  cbTest.checked = true;
  cbTest.listeners.get('change')();
  custom1.value = '保留自定义回答';
  custom1.listeners.get('input')();

  let prevented = false;
  for (const fn of f.docListeners.get('keydown') || []) {
    fn({key: 'Escape', preventDefault() { prevented = true; }});
  }
  assert.equal(prevented, true);
  assert.equal(f.$('question-panel').hidden, true);
  assert.equal(f.$('reopen-question-btn').hidden, false);

  f.$('reopen-question-btn').click();
  assert.equal(f.$('question-panel').hidden, false);
  assert.equal(f.$('reopen-question-btn').hidden, true);

  nodes = walk(f.$('question-forms'));
  assert.equal(nodes.filter((n) => n.tag === 'input' && n.type === 'radio')[1].checked, true);
  assert.equal(nodes.filter((n) => n.tag === 'input' && n.type === 'checkbox')[1].checked, true);
  assert.equal(nodes.filter((n) => n.tag === 'textarea')[1].value, '保留自定义回答');

  f.$('question-close').click();
  assert.equal(f.$('question-panel').hidden, true);
  f.$('detail-status').click();
  assert.equal(f.$('question-panel').hidden, false);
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

  f.scope.questionGroups = [{
    kind: 'antigravity',
    id: 'q-turn-2',
    turn_id: 'q-turn-2',
    questions: [{id: 'q0', question: '新问题？', multi: false, options: [{label: 'B'}]}],
  }];
  f.scope.renderQuestions();
  assert.equal(f.$('question-panel').hidden, false);
  assert.equal(f.$('reopen-question-btn').hidden, true);

  f.$('question-close').click();
  f.scope.questionGroups = [];
  f.scope.renderQuestions();
  assert.equal(f.$('question-panel').hidden, true);
  assert.equal(f.$('reopen-question-btn').hidden, true);
});

test('question panel markup and CSS provide sticky header, close button, scrolling body, and reopen pill', () => {
  assert.ok(html.includes('.question-panel[hidden]{display:none!important}'));
  assert.ok(html.includes('.question-head{'));
  assert.ok(html.includes('.question-close{'));
  assert.ok(html.includes('.question-body{'));
  assert.ok(html.includes('.reopen-question-btn{'));
  assert.ok(html.includes('.composer-toolbar:has(.relay-state.connected):has(.followup-state:empty):has(.retry-turn-btn[hidden]):has(.reopen-question-btn[hidden]):has(.carry-over-btn[hidden]):has(#permission-control[hidden]){display:none}'));
  assert.match(html, /\.status\.approval\{[^}]*cursor:pointer/);
  assert.match(html, /<section class="question-panel" id="question-panel" hidden aria-label="等待回答的问题"><div class="question-head"><h3 id="question-title">[^<]+<\/h3><button class="question-close" id="question-close" type="button"[^>]*>×<\/button><\/div><div class="question-body"><div id="question-forms"><\/div><div id="question-notice" class="question-notice" role="status"><\/div><\/div><\/section>/);
  assert.match(html, /<div class="composer-toolbar" id="composer-toolbar">[\s\S]*?<div class="followup-state" id="followup-state" role="status"><\/div><button class="retry-turn-btn" id="retry-turn-btn" type="button" hidden>重试<\/button><button class="reopen-question-btn" id="reopen-question-btn" type="button" hidden>展开待回答问题<\/button>/);
});

test('desktop App takeover card supports single and multiple choices, custom answers, and submission', async () => {
  const posted = [];
  const reconciliations = [];
  const groups = [{
    kind: 'antigravity',
    id: 'desktop-699',
    turn_id: 'desktop-699',
    desktop_only: true,
    can_continue_from_board: true,
    questions: [
      {id: 'q0', question: '选择哪个方案？', multi: false, options: [{label: '方案 A'}, {label: '方案 B'}]},
      {id: 'q1', question: '包含哪些产物？', multi: true, options: [{label: '安装包'}, {label: '校验和'}]},
    ],
  }];
  const f = createInteractiveQuestionFixture({
    provider: 'antigravity',
    groups,
    taskValues: {desktop_awaiting_question: true, pending_questions: groups, awaiting: 'question', awaiting_ticket: groups[0].id, needs_input: true},
  });
  f.scope.refreshQuestions = async opts => { reconciliations.push(opts.force); };
  f.scope.fetch = async (url, opts) => {
    posted.push({url, body: JSON.parse(opts.body)});
    return {ok: true, text: async () => JSON.stringify({ok: true, resolved: true, notice: '答案已提交，已自动继承上下文继续执行'})};
  };
  const takeoverNotice = '提交后看板会自动取消原桌面弹窗并在当前会话继续执行';
  for (const [mode, expectedNotice] of [
    ['cli', '提交后看板会自动继承上下文在当前会话继续执行'],
    ['app_sidecar', takeoverNotice],
    ['app_direct', takeoverNotice],
  ]) {
    groups[0].desktop_continue_mode = mode;
    f.scope.renderQuestions();
    const notice = walk(f.$('question-forms')).find((n) => n.className === 'question-notice');
    assert.equal(notice.textContent, expectedNotice);
  }

  assert.equal(f.$('question-title').textContent, '可直接在看板回答');
  f.scope.renderComposer(f.task);
  assert.equal(f.$('question-title').textContent, '可直接在看板回答');
  assert.equal(f.$('followup-state').textContent, 'Antigravity 正在等待回答，可直接在看板的问题框中选择或填写。');
  const nodes = walk(f.$('question-forms'));
  const radios = nodes.filter((n) => n.tag === 'input' && n.type === 'radio');
  const checkboxes = nodes.filter((n) => n.tag === 'input' && n.type === 'checkbox');
  const textareas = nodes.filter((n) => n.tag === 'textarea');
  assert.equal(radios.length, 2);
  assert.equal(checkboxes.length, 2);
  assert.equal(textareas.length, 2);
  const submit = nodes.find((n) => n.tag === 'button' && n.type === 'submit');
  assert.equal(submit.textContent, '提交答案并继续');
  for (const control of [...radios, ...checkboxes, ...textareas, submit]) assert.equal(control.disabled, false);

  radios[0].checked = true;
  radios[0].listeners.get('change')();
  for (const checkbox of checkboxes) {
    checkbox.checked = true;
    checkbox.listeners.get('change')();
  }
  textareas[1].value = '更新日志';
  textareas[1].listeners.get('input')();
  const form = nodes.find((n) => n.tag === 'form');
  await form.listeners.get('submit')({preventDefault() {}});
  assert.equal(posted.length, 1);
  assert.equal(posted[0].url, `/api/sessions/${f.task.session_id}/questions`);
  assert.equal(posted[0].body.question_id, 'desktop-699');
  assert.deepEqual(posted[0].body.answers, {q0: '方案 A', q1: '安装包、校验和、更新日志'});
  assert.deepEqual(reconciliations, [true]);
  assert.equal(f.scope.isDesktopQuestionAnswered(f.task.session_id, 'desktop-699'), true);
  assert.equal(f.scope.isQuestionAnsweredLocally(f.task.session_id, 'desktop-699'), true);
  assert.equal(f.task.pending_questions, undefined);
  assert.equal(f.task.needs_input, undefined);
});

test('missingQuestionCardTurn reveals 补发问题卡片 on already-completed promised-card turns (Antigravity & Claude) and hides on normal turns', () => {
  const step2818 = '## 设计方案\n' + '细节说明。'.repeat(100) + '\n\n请在下方问题卡片确认 4 个关键设计细节点，确认后我就按你的选择开始实施：';

  // 1. Antigravity completed turn ending with Step 2818 (even with a trailing commentary/process message)
  for (const provider of ['antigravity', 'claude']) {
    const sent = [];
    const optMap = new Map();
    const f = createInteractiveQuestionFixture({
      provider,
      groups: [],
      taskValues: {status: 'completed'},
    });
    f.scope.serverMessages = [
      {role: 'user', text: '请先给出设计方案', phase: null},
      {role: 'assistant', text: step2818, phase: 'final_answer'},
      {role: 'assistant', text: '调用 `read_file`：foo.py', phase: 'commentary'},
    ];
    f.scope.optimisticItems = (id) => {
      if (!optMap.has(id)) optMap.set(id, []);
      return optMap.get(id);
    };
    f.scope.landedCount = () => 0;
    f.scope.renderConversation = () => {};
    f.scope.conversationScroller = {latest() {}};
    f.scope.showTask = () => f.scope.renderComposer(f.task);
    f.scope.sendFollowup = (item) => { sent.push(item); };

    assert.equal(f.scope.missingQuestionCardTurn(f.task), true);
    f.scope.renderComposer(f.task);
    assert.equal(f.$('reopen-question-btn').hidden, false);
    assert.equal(f.$('reopen-question-btn').dataset.mode, 'nudge-question');
    assert.equal(f.$('reopen-question-btn').textContent, '补发问题卡片');
    assert.equal(
      f.$('reopen-question-btn').title,
      '模型上轮提示在问题卡片确认但漏调了提问工具，点击一键让模型补发问题卡片',
    );
    assert.equal(
      f.$('followup-state').textContent,
      '模型上轮提示在问题卡片确认但漏调了提问工具，可点击右侧「补发问题卡片」。',
    );

    // Clicking #reopen-question-btn in nudge-question mode sends the nudge followup and immediately hides the button
    f.$('reopen-question-btn').click();
    assert.equal(sent.length, 1);
    assert.equal(
      sent[0].text,
      '你上一条回复末尾提示在问题卡片确认，但未实际调用结构化提问工具；请不要重复输出上文已写过的方案正文，直接调用提问工具补发对应的问题卡片。',
    );
    assert.equal(optMap.get(f.task.session_id).length, 1);
    assert.equal(f.scope.missingQuestionCardTurn(f.task), false);
    assert.equal(f.$('reopen-question-btn').hidden, true);
  }

  // 2. Normal completed turn ("已修复问题卡片不展示的问题。") must NOT trigger
  const fNormal = createInteractiveQuestionFixture({
    provider: 'antigravity',
    groups: [],
    taskValues: {status: 'completed'},
  });
  fNormal.scope.serverMessages = [
    {role: 'user', text: '修复问题卡片', phase: null},
    {role: 'assistant', text: '已修复问题卡片不展示的问题。', phase: 'final_answer'},
  ];
  assert.equal(fNormal.scope.missingQuestionCardTurn(fNormal.task), false);
  fNormal.scope.renderComposer(fNormal.task);
  assert.equal(fNormal.$('reopen-question-btn').hidden, true);
  assert.equal(fNormal.$('followup-state').textContent, '');

  // 3. Guard rails: running status, codex provider, active followup, or user as last message must return false
  fNormal.scope.serverMessages = [
    {role: 'user', text: '设计', phase: null},
    {role: 'assistant', text: step2818, phase: 'final_answer'},
  ];
  assert.equal(fNormal.scope.missingQuestionCardTurn({...fNormal.task, status: 'running'}), false);
  assert.equal(fNormal.scope.missingQuestionCardTurn({...fNormal.task, provider: 'codex'}), false);
  fNormal.scope.followup = {status: 'running'};
  assert.equal(fNormal.scope.missingQuestionCardTurn(fNormal.task), false);
  fNormal.scope.followup = {status: 'completed', confirmation_pending: true};
  assert.equal(fNormal.scope.missingQuestionCardTurn(fNormal.task), false);
  fNormal.scope.followup = null;
  fNormal.scope.serverMessages.push({role: 'user', text: '我手动追问了', phase: null});
  assert.equal(fNormal.scope.missingQuestionCardTurn(fNormal.task), false);
});

test('renderConversation refreshes composer so #reopen-question-btn appears as soon as serverMessages loads', () => {
  let composerCalls = [];
  const task = {session_id: 'agy-eat-1', provider: 'antigravity', status: 'completed'};
  const scope = {
    selected: task.session_id,
    tasks: [task],
    serverMessages: [
      {role: 'user', text: '请出方案', phase: null},
      {role: 'assistant', text: '请在下方问题卡片确认 4 个关键设计细节点，确认后我就按你的选择开始实施：', phase: 'final_answer'},
    ],
    finalOnly: false,
    messageNodes: new Map(),
    messages: {
      className: '',
      firstChild: null,
      insertBefore(node) { this.children = [...(this.children || []), node]; },
    },
    conversationScroller: {beforeRender() {}, afterRender() {}},
    selectedProvider: () => 'antigravity',
    optimisticItems: () => [],
    messageNode: (item) => ({tag: 'div', dataset: {}, item, nextSibling: null, remove() {}}),
    empty: (t) => ({tag: 'div', textContent: t, nextSibling: null, remove() {}}),
    uiText: (_k, fallback) => fallback,
    renderComposer(t) { composerCalls.push(t); },
  };
  vm.createContext(scope);
  vm.runInContext(legacy('conversation.js'), scope);
  scope.renderConversation();
  assert.equal(composerCalls.length, 1);
  assert.equal(composerCalls[0].session_id, task.session_id);
});
