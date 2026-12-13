'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const vm = require('node:vm');
const {legacy, page} = require('./harness/frontend.cjs');

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.className = '';
    this.text = '';
    this.children = [];
    this.open = false;
    this.dataset = {};
    this.listeners = {};
    this.attributes = {};
    this.classList = {
      contains: name => this.className.split(/\s+/).includes(name),
      add: name => this.classList.toggle(name, true),
      toggle: (name, active) => {
        const classes = new Set(this.className.split(/\s+/).filter(Boolean));
        if (active) classes.add(name);
        else classes.delete(name);
        this.className = [...classes].join(' ');
      },
    };
  }

  get textContent() { return this.text + this.children.map(child => child.textContent).join(''); }
  set textContent(text) { this.replaceChildren(); this.text = String(text); }
  get firstChild() { return this.children[0] || null; }
  get nextSibling() {
    const siblings = this.parentNode?.children;
    return siblings?.[siblings.indexOf(this) + 1] || null;
  }
  append(...nodes) { nodes.forEach(node => this.insertBefore(node, null)); }
  prepend(...nodes) { const first = this.firstChild; nodes.forEach(node => this.insertBefore(node, first)); }
  insertBefore(node, next) {
    node.remove();
    const index = next ? this.children.indexOf(next) : this.children.length;
    assert.ok(index >= 0);
    node.parentNode = this;
    this.children.splice(index, 0, node);
  }
  remove() {
    const siblings = this.parentNode?.children;
    if (siblings) siblings.splice(siblings.indexOf(this), 1);
    this.parentNode = null;
  }
  replaceChildren(...nodes) {
    [...this.children].forEach(node => node.remove());
    this.text = '';
    this.append(...nodes);
  }
  querySelectorAll(selector) {
    const classes = selector.split('.').filter(Boolean);
    return this.children.flatMap(node => [
      ...(classes.every(name => node.classList.contains(name)) ? [node] : []),
      ...node.querySelectorAll(selector),
    ]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  fire(name, event) { return this.listeners[name]?.(event); }
}

const user = {role: 'user', text: '原业务问题', timestamp: 1700000000};
const answer = {role: 'assistant', phase: 'final_answer', text: '原业务回复', turn_metrics: {tokens: 42, duration_ms: 1000}};
const newAnswer = {...answer, text: '新的业务回复'};
const requestId = 'worktree_conflict_example';
function conflict(item, overrides = {}) {
  return {
    ...item,
    worktree_conflict_child: true,
    worktree_conflict_group: 'conflict:' + requestId,
    worktree_conflict_attempt: 2,
    worktree_conflict_branch: 'main',
    worktree_conflict_files: ['a.js', 'b.css'],
    worktree_conflict_state: 'completed',
    ...overrides,
  };
}
const trigger = conflict({...user, text: '【Tower 内部任务】解冲突并复测（第 2 次）', timestamp: 1700000100},
  {worktree_conflict_trigger: true});
const processStep = conflict({role: 'assistant', phase: 'commentary', text: '正在合并冲突文件'});
const finalReply = conflict({...answer, text: '冲突已修复且复测通过', turn_metrics: {tokens: 999, duration_ms: 30000}});

function fixture({team = false} = {}) {
  const messages = new Element('div');
  const jump = new Element('button');
  const label = new Element('span');
  const view = new Element('div');
  const frames = new Map();
  let sequence = 0, observer, scrollTop = 0, extraHeight = 0;
  const heightOf = node => node.classList.contains('worktree-conflict-process') ? (node.open ? 260 : 38) : 580;
  Object.assign(view, {clientHeight: 500, clientWidth: 390, getBoundingClientRect: () => ({top: 0})});
  Object.defineProperties(view, {
    scrollHeight: {get: () => messages.children.reduce((sum, node) => sum + heightOf(node), extraHeight)},
    scrollTop: {
      get: () => scrollTop,
      set: value => { scrollTop = Math.max(0, Math.min(value, view.scrollHeight - view.clientHeight)); },
    },
  });
  messages.getBoundingClientRect = () => ({height: view.scrollHeight});
  const task = {session_id: 's1', status: 'completed', worktree: {status: 'active', branch_name: 'branch'}};
  if (team) task.team = {enabled: true, status: 'settled'};
  let latestUserTime, copied;
  const context = vm.createContext({
    messages, selected: task.session_id, tasks: [task], selectionGeneration: 1, finalOnly: true,
    messageNodes: new Map(), serverMessages: [], currentTurnMetrics: null, optimisticItems: () => [],
    document: {
      createElement(tag) {
        const node = new Element(tag);
        node.getBoundingClientRect = () => {
          let top = -view.scrollTop;
          for (const child of messages.children) {
            if (child === node) break;
            top += heightOf(child);
          }
          return {top, bottom: top + heightOf(node)};
        };
        return node;
      },
      getElementById: id => ({'scroll-bottom-btn': jump, 'scroll-bottom-label': label})[id],
    },
    numberFormat: new Intl.NumberFormat('zh-CN'),
    dateTime: new Intl.DateTimeFormat('zh-CN', {timeZone: 'UTC', timeStyle: 'short'}),
    selectedProvider: () => 'codex',
    assistantLabel: el => { el.textContent = 'Codex'; },
    optimisticNode: item => Object.assign(context.document.createElement('div'), {textContent: item.text}),
    renderMarkdown: (el, text) => { el.textContent = text; },
    decorateTeamStepSummary: (el, item) => { el.textContent = item.team_meta.role_id; },
    liveThinkingCardNode: () => Object.assign(new Element('div'), {className: 'live-thinking-card'}),
    subagentLiveCardNode: () => Object.assign(new Element('div'), {className: 'live-subagents-card'}),
    activeSubagentsOf: task => task.active_subagents || [],
    empty: text => Object.assign(new Element('div'), {textContent: text}),
    requestAnimationFrame: fn => { frames.set(++sequence, fn); return sequence; },
    cancelAnimationFrame: id => frames.delete(id),
    ResizeObserver: class { constructor(fn) { observer = fn; } observe() {} },
    copyText: async text => { copied = text; return true; },
    clearTimeout() {}, setTimeout() {},
    Tatai: {approvals: {setLatestUserMessageTime: (_sid, time) => { latestUserTime = time; }}},
  });
  vm.runInContext(legacy('conversation.js', 'conversation-scroll.js', 'messages.js', 'usage.js', 'worktree.js'), context);
  context.conversationScroller = context.createConversationScroller(view, messages);
  let renderSignal;
  const {afterRender} = context.conversationScroller;
  context.conversationScroller.afterRender = options => {
    renderSignal = options;
    afterRender(options);
  };
  const flush = () => {
    observer();
    for (const [id, fn] of [...frames]) {
      frames.delete(id);
      fn();
    }
  };
  return {
    context, messages, task, view, jump, label, flush,
    renderSignal: () => renderSignal,
    latestUserTime: () => latestUserTime,
    copied: () => copied,
    addHeight: height => { extraHeight += height; },
    groups: () => messages.querySelectorAll('.worktree-conflict-process'),
    render(items) {
      context.serverMessages = items;
      context.renderConversation();
      flush();
    },
    summaryRefresh() {
      context.syncWorktreeConflictConversation(task);
      flush();
    },
  };
}

for (const team of [false, true]) {
  test((team ? '编队' : '单 Agent') + '的解冲突终答和过程折叠，触发说明可展开和复制', async () => {
    const h = fixture({team});
    const entry = team ? {...processStep, phase: 'final_answer',
      team_meta: {kind: 'role_reply', role_id: '2-1', is_intermediate: true}} : processStep;
    h.render([user, answer, trigger, entry, finalReply]);
    const [details] = h.groups();
    assert.equal(h.groups().length, 1);
    assert.equal(details.tagName, 'DETAILS');
    assert.equal(details.open, false);
    assert.equal(details.children[0].tagName, 'SUMMARY');
    assert.match(details.children[0].textContent, /自动合回解冲突已完成第 2 次 · 2 个冲突文件/);
    assert.equal(h.messages.querySelectorAll('.message.user').length, 1);
    assert.equal(details.querySelector('.message.user'), null);
    assert.equal(h.messages.querySelector('.team-orchestration-group'), null);
    assert.equal(h.messages.children.at(-1), details);

    details.open = true;
    details.fire('toggle');
    const body = details.querySelector('.worktree-conflict-process-body');
    assert.match(body.textContent, /正在合并冲突文件/);
    assert.match(body.textContent, /冲突已修复且复测通过/);
    assert.ok(body.querySelector(team ? '.team-step-details' : '.process-entry'));
    const note = body.querySelector('.worktree-conflict-trigger-note');
    assert.match(note.textContent, /系统自动触发解冲突（第 2 次）/);
    assert.match(note.textContent, /目标分支 main/);
    assert.match(note.textContent, /a\.js.*b\.css/);
    assert.equal(note.children.at(-1).tagName, 'DETAILS');
    await note.querySelector('.copy-button').fire('click', {preventDefault() {}, stopPropagation() {}});
    assert.equal(h.copied(), trigger.text);

    h.context.messageNodes.clear();
    h.render([user, answer, trigger, entry, {...finalReply, text: '定向复测通过'}]);
    assert.equal(h.groups()[0].open, true, '同一 foldKey 重建后仍记住展开态');
    assert.match(h.groups()[0].textContent, /定向复测通过/);
    assert.equal(h.latestUserTime(), user.timestamp);
  });
}

test('带真实待确认卡的冲突轮仍只有一个折叠条，确认组件在折叠条外', () => {
  const h = fixture({team: true});
  const question = conflict({role: 'assistant', phase: 'commentary', asks_question: true, text: '需要确认合并结果'});
  const confirmation = {role: 'user', kind: 'user_confirmation', text: '确认使用当前结果', timestamp: 1700000200};
  h.render([user, answer, trigger, question, confirmation, processStep, finalReply]);
  const [details] = h.groups();
  assert.equal(h.groups().length, 1);
  assert.equal(details.open, false);
  assert.equal(h.messages.querySelector('.is-question-prompt').parentNode, h.messages);
  assert.equal(h.messages.querySelector('.user-confirmation-card').parentNode, h.messages);
  assert.match(details.textContent, /冲突已修复且复测通过/);
  assert.equal(h.latestUserTime(), user.timestamp);
});

test('仅最后一个冲突组随 Worktree 摘要状态更新，运行时隐藏独立大卡片', () => {
  const h = fixture();
  const previous = conflict(trigger, {worktree_conflict_group: 'conflict:idx:2', worktree_conflict_attempt: 1});
  h.render([user, answer, previous, {...user, text: '下一轮'}, answer, {...trigger, worktree_conflict_manual: true}]);
  const [history, current] = h.groups();
  assert.equal(history.dataset.state, 'completed');
  h.task.status = 'running';
  h.task.turn_started_at = 1700000100;
  h.task.active_subagents = [{id: 'worker'}];
  h.task.worktree_conflict_running = true;
  h.summaryRefresh();
  assert.equal(history.dataset.state, 'completed');
  assert.equal(current.dataset.state, 'running');
  assert.match(current.children[0].textContent, /合回解冲突中/);
  assert.equal(h.messages.querySelector('.live-subagents-card'), null);
  h.task.active_subagents = [];
  h.context.renderConversation();
  assert.equal(h.messages.querySelector('.live-thinking-card'), null);

  h.task.status = 'completed';
  h.task.worktree_conflict_running = false;
  h.task.worktree.latest_integration_job = {state: 'merged', conflict_attempts: 2, meta: {request_id: requestId}};
  h.summaryRefresh();
  assert.equal(current.dataset.state, 'completed');
  assert.match(current.children[0].textContent, /已完成/);
  h.task.worktree.auto_merge = {state: 'blocked', blocker: 'conflict_limit_reached', request_id: requestId};
  h.summaryRefresh();
  assert.equal(current.dataset.state, 'blocked');
  assert.match(current.children[0].textContent, /未完成/);
  h.task.worktree.auto_merge = {state: 'resolving_conflict', request_id: 'worktree_conflict_new'};
  h.summaryRefresh();
  assert.equal(current.dataset.state, 'completed', '后续任务的状态不会套用到旧折叠条');
});

test('冲突更新保留贴底和向上阅读位置，后续业务回复恢复原有行为', () => {
  const h = fixture();
  h.render([user, answer]);
  const bottom = h.view.scrollTop;
  h.task.worktree_conflict_running = true;
  h.render([user, answer, trigger]);
  assert.equal(h.renderSignal().hasNewMessages, false);
  assert.equal(h.view.scrollTop, bottom, '新增折叠条不抢占贴底位置');
  h.render([user, answer, trigger, processStep]);
  h.addHeight(34);
  h.flush();
  assert.equal(h.view.scrollTop, bottom, '延迟布局通知不把视口拉底');
  h.render([user, answer, trigger, processStep]);
  assert.equal(h.view.scrollTop, bottom, '无内容变化的重绘保持原位置');

  h.task.worktree_conflict_running = false;
  h.render([user, answer, trigger, processStep, finalReply, {...user, text: '继续'}, newAnswer]);
  assert.equal(h.view.scrollTop, h.view.scrollHeight - h.view.clientHeight);
  h.view.fire('wheel', {deltaY: -200});
  h.view.scrollTop -= 200;
  h.view.fire('scroll');
  const readingPosition = h.view.scrollTop;
  const retry = {...trigger, worktree_conflict_group: 'conflict:retry'};
  h.render([...h.context.serverMessages, retry]);
  assert.equal(h.renderSignal().hasNewMessages, false);
  h.addHeight(10);
  h.flush();
  assert.equal(h.view.scrollTop, readingPosition);
  assert.equal(h.jump.hidden, false);
  assert.equal(h.jump.classList.contains('has-new'), false);
  assert.equal(h.label.hidden, true);

  h.render([...h.context.serverMessages, {...user, text: '再问一轮'}, newAnswer]);
  assert.equal(h.renderSignal().hasNewMessages, true);
  assert.equal(h.view.scrollTop, readingPosition, '已有向上阅读意图在业务回复后仍然有效');
  assert.equal(h.jump.classList.contains('has-new'), true);
  h.context.conversationScroller.latest();
  h.flush();
  assert.equal(h.view.scrollTop, h.view.scrollHeight - h.view.clientHeight, '主动追问可以直接恢复贴底');
  assert.equal(h.jump.classList.contains('has-new'), false);
  h.context.selectionGeneration++;
  h.context.selected = 's2';
  h.context.conversationScroller.reset();
  h.render([user, answer, trigger]);
  assert.equal(h.view.scrollTop, h.view.scrollHeight - h.view.clientHeight);
});

test('历史冲突补写在业务回复之前时，视口仍锚定同一条业务回复', () => {
  const h = fixture();
  const nextUser = {...user, text: '下一轮业务问题'};
  h.render([user, answer, nextUser, newAnswer]);
  const offset = h.messages.children.at(-1).getBoundingClientRect().top;
  h.render([user, answer, trigger, processStep, finalReply, nextUser, newAnswer]);
  assert.equal(h.messages.children.at(-1).getBoundingClientRect().top, offset);
  assert.equal(h.renderSignal().hasNewMessages, false);
});

test('首屏、会话 ID、选择代次、模式和 provider 切换均不发出新消息信号', () => {
  const h = fixture();
  const render = (tail, expected) => {
    h.render([user, {...answer, text: tail}]);
    assert.equal(h.renderSignal().hasNewMessages, expected, tail);
  };
  render('首屏', false);
  h.context.selected = 's2';
  render('切会话 ID', false);
  h.context.selectionGeneration++;
  render('切选择代次', false);
  h.context.finalOnly = false;
  render('切可见模式', false);
  h.context.selectedProvider = () => 'claude';
  render('切 provider', false);
  render('同一视图内流式增长', true);
});

test('指标、时间戳、上传状态和历史补写不会冒充尾部更新', () => {
  const h = fixture();
  const render = (items, expected) => {
    h.render(items);
    assert.equal(h.renderSignal().hasNewMessages, expected);
  };
  render([user, answer], false);
  const withMetrics = {...answer, timestamp: 1700000015, turn_metrics: {tokens: 50},
    current_turn_metrics: {duration_ms: 2000}, _uploadTransport: 'inline'};
  render([user, withMetrics], false);
  const edited = {...user, text: '修订历史问题'};
  render([edited, withMetrics], false);
  const historical = {...user, text: '回填历史问题', timestamp: user.timestamp - 100};
  const retimedTail = {...withMetrics, timestamp: 1700000016};
  render([edited, historical, retimedTail], false);
  const earlier = {...historical, text: '更早的历史问题', timestamp: user.timestamp - 200};
  render([earlier, edited, historical, retimedTail], false);
  render([earlier, edited, historical, {...retimedTail, text: '流式增长'}, newAnswer], true);
});

test('finalOnly 只计可见进度，覆盖实时指标 tick、流式增长及过程切终答', () => {
  const h = fixture();
  const render = (items, expected) => {
    h.render(items);
    assert.equal(h.renderSignal().hasNewMessages, expected);
  };
  const progress = {role: 'assistant', phase: 'commentary', text: '正在准备'};
  render([user, answer], false);
  render([user, answer, progress], false);
  render([user, answer, {...progress, text: '隐藏的过程补写'}], false);
  h.task.status = 'running';
  h.context.liveTurnMetricsInfo = () => ({text: '用时 2 秒'});
  render([user, answer, progress], true);
  h.context.liveTurnMetricsInfo = () => ({text: '用时 3 秒'});
  render([user, answer, progress], false);
  render([user, answer, progress, {...progress, text: '正在验证'}], true);
  render([user, answer, progress, {...progress, text: '验证完成'}], true);
  h.task.status = 'completed';
  render([user, answer, progress, {...progress, text: '验证完成'}, newAnswer], true);
  render([user, answer, progress, {...progress, text: '验证完成'}, newAnswer], false);
});

test('实时过程组追加同文本步骤也发出新消息信号', () => {
  const h = fixture();
  h.task.status = 'running';
  const step = {role: 'assistant', phase: 'commentary', text: '正在验证'};
  h.render([user, answer, step]);
  assert.equal(h.renderSignal().hasNewMessages, false);
  h.render([user, answer, step, {...step}]);
  assert.equal(h.renderSignal().hasNewMessages, true);
  h.render([user, answer, step, {...step}]);
  assert.equal(h.renderSignal().hasNewMessages, false);
});

test('多个本端回显被抑制，回显同批的真实新回复仍产生信号', () => {
  const h = fixture();
  let pending = [];
  h.context.optimisticItems = () => pending;
  const render = (items, expected) => {
    h.render(items);
    assert.equal(h.renderSignal().hasNewMessages, expected);
  };
  render([user, answer], false);
  pending = [{requestId: 'first', text: '第一个本端问题', state: 'delivered'},
    {requestId: 'second', text: '第二个本端问题', state: 'delivered'}];
  render([user, answer], false);
  const first = {role: 'user', request_id: 'first', text: '第一个本端问题'};
  const second = {role: 'user', text: '带宿主包装的第二个本端问题'};
  pending = [];
  render([user, answer, first, second], false);
  pending = [{requestId: 'third', text: '第三个本端问题', state: 'delivered'}];
  render([user, answer, first, second], false);
  pending = [];
  const third = {role: 'user', request_id: 'third', text: '第三个本端问题'};
  render([user, answer, first, second, third, newAnswer], true);
  render([user, answer, first, second, third, newAnswer, {...third, request_id: 'external'}], true);
});

test('本端回显替换 finalOnly 实时过程条时，同样抑制等长更新', () => {
  const h = fixture();
  h.task.status = 'running';
  let pending = [{requestId: 'ours', text: '本端发送', state: 'delivered'}];
  h.context.optimisticItems = () => pending;
  const progress = {role: 'assistant', phase: 'commentary', text: '正在准备'};
  h.render([user, answer, progress]);
  pending = [];
  h.render([user, answer, progress, {role: 'user', request_id: 'ours', text: '本端发送'}]);
  assert.equal(h.renderSignal().hasNewMessages, false);
});

test('列表显示冲突状态和受阻文件，统计回退使用最近业务回复', () => {
  const h = fixture();
  const badges = () => h.context.worktreeRowBadges(h.task);
  const signature = () => h.context.worktreeRowSignature(h.task);
  const idle = signature();
  h.task.worktree_conflict_running = true;
  assert.notEqual(signature(), idle);
  assert.equal(badges().at(-1).textContent, '解冲突中');
  h.task.worktree_conflict_running = false;
  h.task.worktree.auto_merge = {state: 'conflict_returning'};
  assert.equal(badges().at(-1).textContent, '解冲突中');
  h.task.worktree.auto_merge = {state: 'blocked', blocker: 'merge_conflict', conflict_files: ['a.js']};
  assert.equal(badges().at(-1).textContent, '冲突受阻');
  assert.match(badges().at(-1).title, /合并预检发现冲突\na\.js/);
  h.task.worktree.auto_merge.blocker = 'conflict_limit_reached';
  assert.equal(badges().at(-1).textContent, '冲突受阻');

  h.render([user, answer, trigger, finalReply]);
  assert.equal(h.context.selectedTurnMetrics(h.task), answer.turn_metrics);
  h.context.currentTurnMetrics = finalReply.turn_metrics;
  assert.equal(h.context.selectedTurnMetrics(h.task), answer.turn_metrics);
  assert.match(h.context.usageText(h.task), /42 tok/);
  h.task.status = 'running';
  h.task.worktree_conflict_running = true;
  assert.match(h.context.usageText(h.task), /42 tok/);
  assert.equal(h.latestUserTime(), user.timestamp);
  assert.match(page(), /\.final-only-mode \.worktree-conflict-process \.message\.process\s*\{\s*display: block;/);
});
