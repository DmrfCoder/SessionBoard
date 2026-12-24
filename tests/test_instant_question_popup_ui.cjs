'use strict';

const assert = require('node:assert/strict');
const {test} = require('node:test');
const vm = require('node:vm');
const {legacy} = require('./harness/frontend.cjs');

const A = '11111111-1111-4111-8111-111111111111';
const B = '22222222-2222-4222-8222-222222222222';
const questionsPath = id => `/api/sessions/${id}/questions`;
const messagesPath = id => `/api/sessions/${id}/messages?tail=40&pv=3`;
const afterRequests = () => new Promise(resolve => setImmediate(resolve));

function question(id, text) {
  return {
    id, turn_id: `turn-${id}`, kind: 'codex',
    questions: [{id: 'choice', question: text, options: [{label: '确认', description: '继续执行'}, {label: '暂停'}]}],
  };
}

function session(id, group, fields = {}) {
  return {
    session_id: id, provider: 'codex', status: 'running', content_stamp: '1:running',
    ...(group && {awaiting: 'question', awaiting_ticket: group.id, needs_input: true, pending_questions: [group]}),
    ...fields,
  };
}

function descendants(node) {
  return node.children.flatMap(child => [child, ...descendants(child)]);
}

function node(tag) {
  return {
    tag, hidden: false, value: '', dataset: {}, children: [], listeners: new Map(),
    classList: {add() {}, toggle() {}},
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    addEventListener(type, handler) { this.listeners.set(type, handler); },
    querySelectorAll() { return descendants(this).filter(child => child.tag === 'input' && child.type === 'radio'); },
    setAttribute() {},
  };
}

function fixture(tasks, {guest = false} = {}) {
  const controls = new Map(), saved = new Map(), requests = [];
  const $ = id => {
    if (!controls.has(id)) controls.set(id, node('div'));
    return controls.get(id);
  };
  const panel = $('question-panel'), forms = $('question-forms');
  const detailAt = [], panelWrites = [];
  let hidden = true, epoch = 'local', now = 1000;
  Object.defineProperty(panel, 'hidden', {
    get: () => hidden,
    set(value) { hidden = value; panelWrites.push(value); },
  });
  const storage = {getItem: key => saved.get(key), setItem: (key, value) => saved.set(key, value)};
  const scope = vm.createContext({
    $, AbortController, boardBase: '', boardPath: path => path,
    Date: class extends Date { static now() { return now; } },
    document: {createElement: node, visibilityState: 'hidden'},
    localStorage: storage, window: {localStorage: storage},
    location: {pathname: '/', search: ''}, history: {state: null, replaceState() {}},
    setTimeout() {}, clearTimeout() {}, requestAnimationFrame() {}, cancelAnimationFrame() {},
    isMobileLayout: () => false, isListVisible: () => true, saveListScroll() {}, listScrollFrame: 0,
    isShareGuest: () => guest, currentComputerEpoch: () => epoch,
    isCurrentComputerEpoch: requestEpoch => requestEpoch === epoch,
    draft: null, conversation: $('conversation'), messages: $('messages'), list: $('list'),
    createConversationScroller: () => ({reset() {}}), clearPendingPhotos() {}, schedulePromptResize() {},
    renderList() {}, renderComposer() {}, renderConversation() {}, refreshFollowup() {}, refreshConfirmation() {},
    showCachedConversation() { detailAt.push(panel.hidden); }, showTask() {},
    optimisticItems: () => [], empty: () => node('div'), newRequestId: () => 'reply-1',
    fetch(path, options = {}) {
      return new Promise((resolve, reject) => {
        requests.push({
          path, options, reject,
          reply: data => resolve({ok: true, text: async () => JSON.stringify(data)}),
        });
      });
    },
  });
  vm.runInContext(legacy('prompt-drafts.js', 'message-cache.js', 'state.js', 'api.js', 'sync.js', 'questions.js', 'navigation.js', 'refresh.js'), scope);
  const run = code => vm.runInContext(code, scope);
  scope.initialTasks = tasks;
  run('tasks=initialTasks');
  const latest = (path, method = 'GET') => {
    const request = requests.findLast(r => (r.path === path || path === '/api/sessions' && r.path.startsWith('/api/sessions?')) && (r.options.method || 'GET') === method);
    assert.ok(request, `expected ${method} ${path}`);
    return request;
  };
  const elements = tag => descendants(forms).filter(child => child.tag === tag);
  return {
    scope, run, panel, panelWrites, forms, detailAt, requests, latest, elements, $,
    setEpoch: next => { epoch = next; },
    advanceTime: ms => { now += ms; },
    questionText: () => elements('legend').map(el => el.textContent),
  };
}

test('click opens the complete preloaded card synchronously while questions and messages are pending', () => {
  const f = fixture([session(A, question('first', '现在继续？'))]);
  f.scope.navigateToTask(A);

  assert.deepEqual(f.detailAt, [false], 'visible before attempting to load cached messages');
  assert.deepEqual(f.panelWrites, [false], 'no intermediate hide on click');
  assert.equal(f.panel.hidden, false);
  assert.deepEqual(f.questionText(), ['现在继续？']);
  assert.deepEqual(f.elements('input').map(el => [el.value, el.disabled]), [['确认', false], ['暂停', false]]);
  assert.equal(f.elements('small')[0].textContent, '继续执行');
  assert.deepEqual(f.requests.map(r => r.path), [messagesPath(A), questionsPath(A)]);
});

test('switching starts questions for B while A is in flight and ignores A after B renders', async () => {
  const f = fixture([session(A), session(B)]);
  f.scope.select(A);
  const a = f.scope.refreshQuestions();
  assert.equal(f.scope.refreshQuestions(), a);
  f.scope.select(B);
  const b = f.scope.refreshQuestions();
  assert.notEqual(b, a);
  assert.deepEqual(f.requests.map(r => r.path), [messagesPath(A), questionsPath(A), questionsPath(B)]);

  f.latest(questionsPath(B)).reply({connected: true, pending: [question('b', '会话 B 的问题')]});
  await b;
  assert.equal(f.scope.questionLoading, true, 'A remains pending after B completes');
  assert.deepEqual(f.questionText(), ['会话 B 的问题']);
  f.latest(questionsPath(A)).reply({connected: true, pending: [question('a', '会话 A 的旧问题')]});
  await a;
  assert.deepEqual(f.questionText(), ['会话 B 的问题']);
  assert.equal(f.scope.questionLoading, false);
});

test('the same session ID on a new computer starts a new read and ignores stale errors', async () => {
  const f = fixture([session(A)]);
  f.scope.select(A);
  const old = f.scope.refreshQuestions();
  const oldRequest = f.latest(questionsPath(A));
  f.setEpoch('remote');
  const current = f.scope.refreshQuestions();
  assert.notEqual(current, old);
  f.latest(questionsPath(A)).reply({connected: true, pending: [question('remote', '远端问题')]});
  await current;
  oldRequest.reject(Error('旧连接失败'));
  await old;
  assert.deepEqual(f.questionText(), ['远端问题']);
  assert.equal(f.run('questionConnected'), true);
  assert.equal(f.$('question-notice').textContent, '');
});

test('list refresh hydrates before messages, reuses the rendered form and preserves drafts and dismissal', async () => {
  const group = question('arrived', '收到新问题？');
  const f = fixture([session(A)]);
  f.run('selected=initialTasks[0].session_id;tasksHydratedFromCache=true');
  const refresh = f.scope.refreshOnce();
  f.latest('/api/sessions').reply({sessions: [session(A, group, {questions_connected: false})]});
  await afterRequests();
  assert.equal(f.panel.hidden, false);
  assert.deepEqual(f.questionText(), ['收到新问题？']);
  assert.equal(f.elements('input')[0].disabled, true);
  assert.deepEqual(f.requests.map(r => r.path), ['/api/sessions?include_archived=0', questionsPath(A), messagesPath(A)]);
  f.latest(questionsPath(A)).reply({connected: true, pending: [group]});
  f.latest(messagesPath(A)).reply({revision: 1, stamp: '1:running', messages: []});
  await refresh;

  const editor = f.elements('textarea')[0];
  editor.value = '先保留未提交的答案';
  editor.listeners.get('input')();
  const identical = f.scope.refreshOnce();
  f.latest('/api/sessions').reply({sessions: [session(A, group)]});
  await afterRequests();
  assert.equal(f.elements('textarea')[0], editor, 'same questions leave the focused editor mounted');
  f.latest(questionsPath(A)).reply({connected: true, pending: [group]});
  await identical;

  f.scope.dismissQuestionPanel();
  const dismissedForm = f.elements('form')[0];
  for (const task of [session(A, group), session(A)]) {
    const nextRefresh = f.scope.refreshOnce();
    f.latest('/api/sessions').reply({sessions: [task]});
    await afterRequests();
    assert.equal(f.panel.hidden, true);
    assert.equal(f.elements('form')[0], dismissedForm, 'a list without a payload preserves questions pending reconciliation');
    assert.equal(f.elements('textarea')[0].value, '先保留未提交的答案');
    f.latest(questionsPath(A)).reply({connected: true, pending: [group]});
    await nextRefresh;
  }

  f.scope.select(A);
  f.latest(questionsPath(A)).reply({connected: true, pending: [group]});
  await f.scope.refreshQuestions();
  assert.equal(f.panel.hidden, true, 'opening a session with no list payload keeps its dismissal');
  f.scope.reopenQuestionPanel();
  assert.equal(f.elements('textarea')[0].value, '先保留未提交的答案');
});

test('resolved submission forces a fresh read and suppresses older list and question replies', async () => {
  const group = question('submit', '确认发送？');
  const f = fixture([session(A, group)]);
  f.scope.refreshMessages = async () => {};
  f.scope.select(A);
  const old = f.scope.refreshQuestions();
  const oldRequest = f.latest(questionsPath(A));
  const listRefresh = f.scope.refreshOnce();

  const option = f.elements('input')[0];
  option.checked = true;
  option.listeners.get('change')();
  const submit = f.elements('form')[0].listeners.get('submit')({preventDefault() {}});
  const post = f.latest(questionsPath(A), 'POST');
  assert.deepEqual(JSON.parse(post.options.body).answers, {choice: '确认'});
  post.reply({resolved: true, notice: '已提交'});
  await afterRequests();

  assert.equal(f.panel.hidden, true);
  assert.equal(f.run('tasks[0].pending_questions'), undefined);
  assert.equal(f.run('tasks[0].awaiting'), undefined);
  assert.equal(f.run('tasks[0].needs_input'), undefined);
  const forced = f.latest(questionsPath(A));
  assert.notEqual(forced, oldRequest);
  f.latest('/api/sessions').reply({sessions: [session(A, group)]});
  await afterRequests();
  assert.equal(f.panel.hidden, true, 'the stale list cannot reopen the submitted question');
  assert.equal(f.run('tasks[0].pending_questions'), undefined);
  assert.equal(f.latest(questionsPath(A)), forced, 'the list refresh awaits the forced request');

  forced.reply({connected: true, pending: [group]});
  await Promise.all([submit, listRefresh]);
  oldRequest.reply({connected: true, pending: [group]});
  await old;
  assert.equal(f.panel.hidden, true);
  assert.equal(f.scope.isQuestionAnsweredLocally(A, group.id), true);
  assert.equal(f.scope.isQuestionAnsweredLocally(B, group.id), false);
  f.advanceTime(30000);
  assert.equal(f.scope.isQuestionAnsweredLocally(A, group.id), false);
  const later = f.scope.refreshQuestions();
  f.latest(questionsPath(A)).reply({connected: true, pending: [group]});
  await later;
  assert.equal(f.panel.hidden, false);
  assert.equal(f.elements('button').find(el => el.type === 'submit').disabled, false);
});

test('disk snapshots drop question payloads when saved and when opening an older format', () => {
  const task = session(A, question('cached', '快照问题'), {questions_connected: false});
  const f = fixture([task]);
  const cache = f.run('boardSnapshotCache'), key = f.run('BOARD_SNAPSHOT_PREFIX') + 'local';
  cache.save('', {tasks: [task], selected: A});
  const savedTask = JSON.parse(f.scope.localStorage.getItem(key)).tasks[0];
  assert.equal('pending_questions' in savedTask, false);
  assert.equal('questions_connected' in savedTask, false);
  assert.equal(savedTask.awaiting, 'question');

  f.scope.localStorage.setItem(key, JSON.stringify({tasks: [task], selected: A}));
  const restored = cache.load('');
  assert.equal(restored.selected, A);
  assert.equal('pending_questions' in restored.tasks[0], false);
  assert.equal('questions_connected' in restored.tasks[0], false);
});

test('cold-cache tasks and share guests cannot hydrate a pending question on selection', () => {
  const task = session(A, question('stale', '不应弹出的问题'));
  for (const guest of [false, true]) {
    const f = fixture([task], {guest});
    if (!guest) f.run('tasksHydratedFromCache=true');
    f.scope.select(A);
    assert.equal(f.panel.hidden, true);
    assert.deepEqual(f.questionText(), []);
  }
});
