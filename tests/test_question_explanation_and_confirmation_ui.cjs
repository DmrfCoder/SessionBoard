'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const vm = require('node:vm');
const {legacy} = require('./harness/frontend.cjs');

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.className = '';
    this.children = [];
    this.dataset = {};
    this.open = false;
    this.attributes = {};
    this.textContent = '';
    this.classList = {
      contains: name => this.className.split(/\s+/).includes(name),
      add: name => { this.className += ` ${name}`; },
    };
  }

  get firstChild() { return this.children[0] || null; }

  get nextSibling() {
    const siblings = this.parentNode?.children;
    return siblings?.[siblings.indexOf(this) + 1] || null;
  }

  insertBefore(node, next) {
    node.remove();
    const index = next ? this.children.indexOf(next) : this.children.length;
    assert.ok(index >= 0);
    node.parentNode = this;
    this.children.splice(index, 0, node);
  }

  append(...nodes) { nodes.forEach(node => this.insertBefore(node, null)); }

  prepend(...nodes) {
    const first = this.firstChild;
    nodes.forEach(node => this.insertBefore(node, first));
  }

  remove() {
    const siblings = this.parentNode?.children;
    if (siblings) siblings.splice(siblings.indexOf(this), 1);
    this.parentNode = null;
  }

  querySelectorAll(selector) {
    assert.match(selector, /^\.[\w-]+$/);
    return this.children.flatMap(node => [
      ...(node.classList.contains(selector.slice(1)) ? [node] : []),
      ...node.querySelectorAll(selector),
    ]);
  }

  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }

  setAttribute(name, value) { this.attributes[name] = String(value); }

  addEventListener() {}
}

function harness({team = false} = {}) {
  const messages = new Element('div');
  const selected = 'question-session';
  const task = {session_id: selected, status: 'running', ...(team && {team: {enabled: true, status: 'running'}})};
  const latestUserTimes = [];
  const scope = vm.createContext({
    messages, selected, tasks: [task], messageNodes: new Map(), finalOnly: true,
    document: {createElement: tag => new Element(tag)},
    conversationScroller: {beforeRender() {}, afterRender() {}},
    selectedProvider: () => 'codex',
    assistantLabel: label => { label.textContent = 'Codex'; },
    optimisticItems: () => [],
    dateTime: new Intl.DateTimeFormat('zh-CN', {timeZone: 'UTC', timeStyle: 'short'}),
    renderMarkdown: (el, text) => { el.textContent = text; },
    Tatai: {approvals: {setLatestUserMessageTime: (...args) => latestUserTimes.push(args)}},
  });
  vm.runInContext(legacy('messages.js', 'conversation.js'), scope);
  scope.attachManagedImage = image => { image.src = 'blob:question-image'; };
  return {
    scope, messages, latestUserTimes,
    render(items) { scope.serverMessages = items; scope.renderConversation(); },
    at(index) { return scope.messageNodes.get(`server-${index}`).node; },
  };
}

const initialUser = {role: 'user', text: '请查看验收结果', timestamp: '2026-12-05T12:00:00Z'};
const roleLive = {role: 'assistant', phase: 'commentary', text: '正在检查原始记录', team_meta: {kind: 'role_live', role_id: '3-1'}};
const explanation = '三次超时发生在后台总结阶段。\n\n前两次已切换路由，第三次拆分后重试成功。';
const ask = {kind: 'question', name: 'ask_question'};

test('team question commentary stays visible while the prior orchestration remains open', () => {
  const h = harness({team: true});
  h.render([initialUser, roleLive]);
  const group = h.messages.querySelector('.team-orchestration-group');
  assert.equal(group.open, true);

  const prompt = {...roleLive, text: explanation, asks_question: true, tool_steps: [ask]};
  h.render([initialUser, roleLive, prompt]);
  const bubble = h.at(2);
  assert.deepEqual(h.messages.children, [h.at(0), group, bubble]);
  assert.equal(group.dataset.running, '1');
  assert.equal(group.open, true);
  assert.equal(group.children[0].querySelector('.team-orchestration-title').textContent, '编排进行中');
  assert.ok(bubble.classList.contains('is-question-prompt'));
  assert.ok(!bubble.classList.contains('process'));
  assert.equal(bubble.querySelector('.process-details'), null);
  assert.equal(bubble.querySelector('.message-head').children[1].textContent, '待确认说明');
  const [body, tools] = bubble.querySelector('.bubble').children;
  assert.equal(body.textContent, explanation);
  assert.equal(tools.className, 'tool-steps-fold');
  assert.equal(tools.open, false);
  assert.ok(h.messages.classList.contains('final-only-mode'));

  h.render([initialUser, roleLive, prompt, {role: 'assistant', phase: 'final_answer', text: '已完成验收'}]);
  assert.equal(group.dataset.running, '0');
  assert.equal(group.open, false);
  assert.equal(h.at(2), bubble);
});

test('ordinary commentary and empty or automatic question summaries remain folded', () => {
  for (const item of [
    roleLive,
    {...roleLive, text: '调用 `ask_question`', asks_question: true, tool_steps: [ask]},
    {...roleLive, text: '  ', asks_question: true},
  ]) {
    const h = harness({team: true});
    h.render([initialUser, item]);
    const group = h.messages.querySelector('.team-orchestration-group');
    assert.equal(h.at(1).parentNode, group.querySelector('.team-orchestration-body'));
    assert.ok(h.at(1).querySelector('.process-details'));
    assert.equal(h.messages.querySelector('.is-question-prompt'), null);
  }
});

test('single-model and historical prompts recognize question steps and preserve their phase', () => {
  const h = harness();
  const commentary = {role: 'assistant', phase: 'commentary', text: explanation};
  for (const tool of [ask, {name: 'ASK_QUESTION'}, {name: 'AskUserQuestion'},
    {name: 'Request_User_Input'}, {name: 'REQUEST_USER_INPUT_ASYNC'}]) {
    h.render([initialUser, {...commentary, tool_steps: [tool]}]);
    const bubble = h.at(1);
    assert.equal(bubble.parentNode, h.messages);
    assert.equal(bubble.querySelector('.process-details'), null);
    assert.equal(bubble.querySelector('.question-prompt-badge').textContent, '待确认说明');
    assert.equal(bubble.querySelector('.bubble').firstChild.textContent, explanation);
  }
  h.render([initialUser, {...commentary, asks_question: true}]);
  assert.ok(h.at(1).querySelector('.question-prompt-badge'));
  h.render([initialUser, {...commentary, team_meta: {kind: 'role_reply', is_intermediate: true}, tool_steps: [ask]}]);
  assert.ok(h.at(1).querySelector('.question-prompt-badge'));
  assert.equal(h.scope.isQuestionPromptBubble({...commentary, kind: 'handoff', tool_steps: [ask]}), false);
  assert.equal(h.scope.isQuestionPromptBubble({...commentary, team_meta: {kind: 'gate'}, tool_steps: [ask]}), false);
});

test('image-only explanations suppress the automatic summary and place tools below the image', () => {
  const h = harness();
  h.render([{...roleLive, text: '调用 `ask_question`', tool_steps: [ask], images: [{alt: '验收截图', url: '/image'}]}]);
  const bubble = h.at(0);
  const [attachments, tools] = bubble.querySelector('.bubble').children;
  assert.equal(attachments.className, 'attachments');
  assert.equal(attachments.firstChild.firstChild.alt, '验收截图');
  assert.equal(tools.className, 'tool-steps-fold');
  assert.ok(bubble.classList.contains('is-question-prompt'));
});

test('submitted card replies stay in the stream and out of the approval timestamp and reuse the cached node', () => {
  const h = harness({team: true});
  const longAnswer = '是不是后台总结阶段的模型超时？\n' + '追问'.repeat(450);
  const reply = {
    role: 'user', text: '两条回复', timestamp: '2026-12-05T12:05:00Z',
    team_meta: {kind: 'user_confirmation', ticket_id: 'ticket-1', source: 'feishu', qa_pairs: [
      {question: '是否同意继续验收？', answer: '同意'},
      {question: '你希望如何收口？', answer: longAnswer},
    ]},
  };
  h.render([initialUser, roleLive, reply]);
  const card = h.at(2);
  const group = h.messages.querySelector('.team-orchestration-group');
  assert.deepEqual(h.messages.children, [h.at(0), group, card]);
  assert.equal(group.open, true);
  assert.equal(card.className, 'message user-confirmation-card');
  assert.equal(card.dataset.kind, 'user_confirmation');
  const head = card.querySelector('.user-confirmation-head');
  assert.equal(head.firstChild.textContent, '已提交卡片回复');
  assert.equal(head.querySelector('.user-confirmation-source').textContent, '飞书');
  assert.match(head.querySelector('.user-confirmation-time').textContent, /^(今天|昨天|12-05) 12:05$/);
  assert.equal(head.querySelector('.copy-button').hidden, false);
  const rows = card.querySelector('.user-confirmation-list').children;
  assert.equal(rows.length, 2);
  assert.deepEqual(rows[0].querySelector('.user-confirmation-q').children.map(node => node.textContent), ['问', '是否同意继续验收？']);
  assert.deepEqual(rows[1].querySelector('.user-confirmation-a').children.map(node => node.textContent), ['答', longAnswer]);
  assert.deepEqual(h.latestUserTimes.at(-1), ['question-session', Date.parse(initialUser.timestamp) / 1000]);

  h.render([initialUser, roleLive, structuredClone(reply)]);
  assert.equal(h.at(2), card);
  const updated = structuredClone(reply);
  updated.team_meta.qa_pairs[1].answer = '补充追问';
  h.render([initialUser, roleLive, updated]);
  assert.notEqual(h.at(2), card);
  assert.equal(h.at(2).querySelectorAll('.user-confirmation-a')[1].children[1].textContent, '补充追问');
  const followup = {...initialUser, timestamp: '2026-12-05T12:07:00Z'};
  h.render([initialUser, roleLive, updated, followup]);
  assert.deepEqual(h.latestUserTimes.at(-1), ['question-session', Date.parse(followup.timestamp) / 1000]);
});

test('legacy card replies and structured answers safely display literal text', () => {
  const h = harness();
  const markup = '<img src=x onerror=alert(1)>\n<strong>追问</strong>';
  const meta = {kind: 'user_confirmation', source: 'board'};
  h.render([{role: 'user', text: markup, team_meta: meta}]);
  const card = h.at(0);
  const fallback = card.querySelector('.user-confirmation-fallback');
  assert.equal(fallback.textContent, markup);
  assert.equal(fallback.children.length, 0);
  assert.equal(card.querySelector('.user-confirmation-source'), null);
  assert.deepEqual(h.latestUserTimes.at(-1), ['question-session', 0]);
  h.render([{role: 'user', text: markup, team_meta: {...meta, qa_pairs: [{question: markup, answer: markup}]}}]);
  for (const selector of ['.user-confirmation-q', '.user-confirmation-a']) {
    const content = h.at(0).querySelector(selector).children[1];
    assert.equal(content.textContent, markup);
    assert.equal(content.children.length, 0);
  }
});

test('question explanation and confirmation card code adds no HTML injection or inline styles', () => {
  const {scope} = harness();
  for (const render of [scope.renderUserConfirmationCard, scope.toolStepsFoldNode, scope.renderConversation]) {
    assert.doesNotMatch(String(render), /\binnerHTML\b|\.style\b|setAttribute\(\s*['"]style['"]/i);
  }
  const existingProcessIcon = /^\s*icon\.innerHTML='<svg[^\n]+';\s*$/m;
  assert.doesNotMatch(String(scope.messageNode).replace(existingProcessIcon, ''), /\binnerHTML\b|\.style\b|setAttribute\(\s*['"]style['"]/i);
});
