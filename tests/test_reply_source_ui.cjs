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

function makeElement(tag) {
  const el = {
    tag,
    children: [],
    dataset: {},
    className: '',
    textContent: '',
    title: '',
    hidden: false,
    open: false,
    parentNode: null,
    get firstChild() { return this.children[0] || null; },
    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 ? (this.parentNode.children[idx + 1] || null) : null;
    },
    append(...nodes) {
      for (const child of nodes) {
        if (child && typeof child === 'object') {
          if (child.parentNode) child.remove();
          child.parentNode = this;
        }
        this.children.push(child);
      }
    },
    insertBefore(node, ref) {
      if (node.parentNode) node.remove();
      node.parentNode = this;
      if (!ref) {
        this.children.push(node);
        return node;
      }
      const idx = this.children.indexOf(ref);
      if (idx < 0) this.children.push(node);
      else this.children.splice(idx, 0, node);
      return node;
    },
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    },
    querySelector(selector) {
      const cls = selector.startsWith('.') ? selector.slice(1) : null;
      const walk = (node) => {
        for (const child of node.children || []) {
          if (!child || typeof child !== 'object') continue;
          if (cls && (child.className || '').split(/\s+/).includes(cls)) return child;
          const found = walk(child);
          if (found) return found;
        }
        return null;
      };
      return walk(this);
    },
    addEventListener() {},
    setAttribute() {},
  };
  return el;
}

function createScope(provider = 'claude') {
  const messagesEl = makeElement('div');
  const scope = {
    JSON, Map, Set, Date, Number,
    Intl,
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    selected: 'sess-1',
    tasks: [{session_id: 'sess-1', provider}],
    selectedProvider: () => provider,
    providerName: () => provider === 'claude' ? 'Claude' : 'Codex',
    assistantLabel(label, _prov, process) { label.textContent = process ? '过程记录' : '最终回复'; },
    boardPath: p => p,
    renderMarkdown(el, src) { el.textContent = src; },
    finalOnly: false,
    serverMessages: [],
    messageNodes: new Map(),
    messages: messagesEl,
    empty: text => Object.assign(makeElement('div'), {className: 'detail-empty', textContent: text}),
    conversationScroller: {beforeRender() {}, afterRender() {}},
    optimisticBySession: new Map(),
    document: {createElement: makeElement},
    setTimeout, clearTimeout,
  };
  vm.createContext(scope);
  vm.runInContext([
    section('  function copyButton(', '  // How many server messages'),
    section('  function optimisticItems(', '  function updateClaudeDelivery('),
    section('  function optimisticNode(', '  async function markRead('),
  ].join('\n'), scope);
  return scope;
}

test('assistant messages display App and CLI badges on both final answers and process logs, while user messages stay clean', () => {
  const scope = createScope('claude');

  const appFinal = scope.messageNode({role: 'assistant', phase: 'final_answer', text: 'App 结论', reply_source: 'app'});
  const appHead = appFinal.children[0];
  assert.equal(appHead.children[0].textContent, '最终回复');
  assert.equal(appHead.children[1].textContent, 'App');
  assert.equal(appHead.children[1].className, 'message-context reply-badge app-badge');
  assert.equal(appHead.children[1].title, '由桌面端 App 回复');

  const cliFinal = scope.messageNode({role: 'assistant', phase: 'final_answer', text: 'CLI 结论', reply_source: 'cli'});
  const cliHead = cliFinal.children[0];
  assert.equal(cliHead.children[0].textContent, '最终回复');
  assert.equal(cliHead.children[1].textContent, 'CLI');
  assert.equal(cliHead.children[1].className, 'message-context reply-badge cli-badge');
  assert.equal(cliHead.children[1].title, '由本机 CLI 回复');

  // Legacy via_cli without reply_source still maps to CLI badge
  const legacyCli = scope.messageNode({role: 'assistant', phase: 'commentary', text: '过程步骤', via_cli: true});
  assert.equal(legacyCli.children[0].children[0].textContent, '过程记录');
  assert.equal(legacyCli.children[0].children[1].textContent, 'CLI');
  assert.equal(legacyCli.children[0].children[1].className, 'message-context reply-badge cli-badge');

  // Assistant process item without reply_source defaults to App badge
  const appProcess = scope.messageNode({role: 'assistant', phase: 'commentary', text: '读取文件'});
  assert.equal(appProcess.children[0].children[0].textContent, '过程记录');
  assert.equal(appProcess.children[0].children[1].textContent, 'App');
  assert.equal(appProcess.children[0].children[1].className, 'message-context reply-badge app-badge');

  // User messages must NEVER render App or CLI reply badges even if via_cli/reply_source is present
  for (const userItem of [
    {role: 'user', text: '普通提问'},
    {role: 'user', text: '看板追问', via_cli: true, reply_source: 'cli'},
    {role: 'user', text: '待确认', confirmation_stage: 'preview', quote: {role: 'assistant', text: '引用'}},
  ]) {
    const node = scope.messageNode(userItem);
    const head = node.children[0];
    const replyBadges = head.children.filter(c => (c.className || '').includes('reply-badge')
      || (c.className || '').includes('cli-badge') || (c.className || '').includes('app-badge'));
    assert.equal(replyBadges.length, 0, `user message must not render reply badge: ${JSON.stringify(userItem)}`);
  }
});

test('renderConversation merges same-source process logs and splits consecutive App and CLI process logs', () => {
  const scope = createScope('codex');
  scope.serverMessages = [
    {role: 'user', text: '问题'},
    {role: 'assistant', phase: 'commentary', text: 'App 步骤 1', reply_source: 'app'},
    {role: 'assistant', phase: 'commentary', text: 'App 步骤 2', reply_source: 'app'},
    {role: 'assistant', phase: 'commentary', text: 'CLI 步骤 1', reply_source: 'cli'},
    {role: 'assistant', phase: 'commentary', text: 'CLI 步骤 2', via_cli: true},
    {role: 'assistant', phase: 'final_answer', text: 'CLI 总结', reply_source: 'cli'},
  ];
  scope.renderConversation();

  // Expect 4 groups: user, App process (2 entries), CLI process (2 entries), CLI final_answer
  assert.equal(scope.messages.children.length, 4);

  const [userNode, appProcNode, cliProcNode, finalNode] = scope.messages.children;
  assert.equal(userNode.className, 'message user');
  assert.equal(appProcNode.className, 'message assistant process');
  assert.equal(appProcNode.children[0].children[1].textContent, 'App');
  assert.equal(appProcNode.querySelector('.process-list').children.length, 2);

  assert.equal(cliProcNode.className, 'message assistant process');
  assert.equal(cliProcNode.children[0].children[1].textContent, 'CLI');
  assert.equal(cliProcNode.querySelector('.process-list').children.length, 2);

  assert.equal(finalNode.className, 'message assistant');
  assert.equal(finalNode.children[0].children[1].textContent, 'CLI');

  // Appending another CLI commentary item before final answer (or at tail) appends cleanly without merging with App
  scope.serverMessages = [
    {role: 'user', text: '问题'},
    {role: 'assistant', phase: 'commentary', text: 'App 步骤 1', reply_source: 'app'},
    {role: 'assistant', phase: 'commentary', text: 'App 步骤 2', reply_source: 'app'},
    {role: 'assistant', phase: 'commentary', text: 'CLI 步骤 1', reply_source: 'cli'},
    {role: 'assistant', phase: 'commentary', text: 'CLI 步骤 2', via_cli: true},
    {role: 'assistant', phase: 'commentary', text: 'CLI 步骤 3', reply_source: 'cli'},
  ];
  scope.renderConversation();
  assert.equal(scope.messages.children.length, 3);
  assert.equal(scope.messages.children[1].querySelector('.process-list').children.length, 2);
  assert.equal(scope.messages.children[2].querySelector('.process-list').children.length, 3);
  assert.equal(scope.messages.children[2].children[0].children[1].textContent, 'CLI');
});

test('dashboard CSS styles reply-badge/cli-badge/app-badge and bumps IndexedDB cache version to 4', () => {
  assert.match(html, /\.reply-badge\{/);
  assert.match(html, /\.cli-badge\{[^}]*#e8f1fa[^}]*#18558a/);
  assert.match(html, /\.app-badge\{[^}]*#eef3f7[^}]*#44596d/);
  assert.match(html, /indexedDB\.open\('session-board-conversations',([4-9]|[1-9]\d+)\)/);
});
