// Frontend tests for Feishu-style group chat sidebar, adaptive single/multi-topic tree,
// per-node default listMode, noise suppression, legacy title cleaning, detail delivery bar, and Strict CSP.
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const {legacy, page} = require('./harness/frontend.cjs');

function makeNode(tag, id = '') {
  const listeners = new Map();
  const classes = new Set();
  const attrs = new Map();
  let innerHtmlWrites = 0;
  const styleStore = {};
  const styleProxy = new Proxy(styleStore, {
    set(target, prop, value) {
      target[prop] = value;
      if (value !== '' && value != null) node._inlineStyleWrites++;
      return true;
    },
  });
  const node = {
    tagName: tag.toUpperCase(),
    id,
    hidden: false,
    disabled: false,
    title: '',
    href: '',
    target: '',
    rel: '',
    textContent: '',
    value: '',
    dataset: {},
    style: styleProxy,
    _inlineStyleWrites: 0,
    get _innerHtmlWrites() { return innerHtmlWrites; },
    get innerHTML() { return ''; },
    set innerHTML(v) { if (v) innerHtmlWrites++; },
    children: [],
    parentNode: null,
    classList: {
      add(...xs) { xs.forEach(x => x && classes.add(x)); },
      remove(...xs) { xs.forEach(x => classes.delete(x)); },
      toggle(x, f) { const on = f === undefined ? !classes.has(x) : !!f; on ? classes.add(x) : classes.delete(x); return on; },
      contains(x) { return classes.has(x); },
    },
    get className() { return [...classes].join(' '); },
    set className(v) { classes.clear(); String(v || '').split(/\s+/).filter(Boolean).forEach(x => classes.add(x)); },
    setAttribute(k, v) {
      attrs.set(k, String(v));
      if (k === 'id') node.id = String(v);
      if (k === 'class') node.className = String(v);
      if (k === 'style') node._inlineStyleWrites++;
    },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    addEventListener(type, fn) { if (!listeners.has(type)) listeners.set(type, []); listeners.get(type).push(fn); },
    dispatch(type, extra = {}) {
      const ev = {type, currentTarget: node, target: node, preventDefault() {}, stopPropagation() {}, ...extra};
      for (const fn of listeners.get(type) || []) fn(ev);
    },
    append(...kids) {
      for (const k of kids) {
        if (k == null) continue;
        const child = typeof k === 'string' ? {nodeType: 3, textContent: k, children: []} : k;
        child.parentNode = node;
        node.children.push(child);
      }
    },
    prepend(...kids) {
      for (const k of [...kids].reverse()) {
        if (k == null) continue;
        const child = typeof k === 'string' ? {nodeType: 3, textContent: k, children: []} : k;
        child.parentNode = node;
        node.children.unshift(child);
      }
    },
    replaceChildren(...kids) { node.children = []; node.append(...kids); },
    insertBefore(child, ref) {
      const idx = ref ? node.children.indexOf(ref) : -1;
      child.parentNode = node;
      if (idx >= 0) node.children.splice(idx, 0, child); else node.children.push(child);
    },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const out = [];
      const matches = el => {
        if (!el || !el.tagName) return false;
        if (sel.startsWith('#')) return el.id === sel.slice(1);
        if (sel.startsWith('.')) return el.classList.contains(sel.slice(1));
        if (sel.includes('.')) {
          const [t, c] = sel.split('.');
          return el.tagName.toLowerCase() === t.toLowerCase() && el.classList.contains(c);
        }
        return el.tagName.toLowerCase() === sel.toLowerCase();
      };
      const walk = el => {
        for (const c of el.children || []) {
          if (matches(c)) out.push(c);
          walk(c);
        }
      };
      walk(node);
      return out;
    },
  };
  return node;
}

function assertTreeStrictCsp(root) {
  const walk = el => {
    if (!el || !el.tagName) return;
    assert.equal(el._innerHtmlWrites || 0, 0, 'unexpected innerHTML on <' + el.tagName + '.' + el.className + '>');
    assert.equal(el._inlineStyleWrites || 0, 0, 'unexpected inline style on <' + el.tagName + '.' + el.className + '>');
    for (const c of el.children || []) walk(c);
  };
  walk(root);
}

function setup(options = {}) {
  const byId = new Map();
  for (const id of [
    'list', 'list-label', 'list-quick-utils', 'host-filters-slot', 'status-filters-slot', 'integrator-dock',
    'integrator-dock-list', 'integrator-dock-toggle', 'integrator-dock-title',
    'integrator-dock-count', 'integrator-dock-summary',
    'detail-topic-bar', 'detail-archive-binding', 'detail-head', 'detail-title', 'detail-id',
    'detail-status', 'detail-usage', 'composer-area',
  ]) {
    byId.set(id, makeNode('div', id));
  }
  const modeButtons = ['recent', 'project', 'group'].map(m => {
    const b = makeNode('button', 'list-mode-' + m);
    b.dataset.mode = m;
    return b;
  });
  const storage = new Map();
  const copied = [];
  const navigated = [];
  const newTaskCalls = [];
  let activeNodeId = options.nodeId || 'local';
  const scope = {
    console, Map, Set, Date, JSON, Math, Array, Object, Number, String, Boolean, RegExp, Intl, URL, URLSearchParams,
    setTimeout, clearTimeout,
    localStorage: {
      getItem: k => storage.has(k) ? storage.get(k) : null,
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: k => storage.delete(k),
    },
    matchMedia: () => ({matches: false}),
    document: {
      createElement: tag => makeNode(tag),
      createElementNS: (_ns, tag) => makeNode(tag),
      createTextNode: text => ({nodeType: 3, textContent: String(text), children: []}),
      getElementById: id => byId.get(id) || null,
      querySelectorAll: sel => sel === '.list-mode button' ? modeButtons : [],
    },
    $: id => byId.get(id) || null,
    list: byId.get('list'),
    tasks: [],
    selected: null,
    draft: null,
    listSignature: '',
    listNotice: '',
    dateTime: new Intl.DateTimeFormat('zh-CN', {hour: '2-digit', minute: '2-digit'}),
    initialTasksLoaded: true,
    savedListScrollTop: 0,
    restoringListScroll: false,
    uiText: (_k, fallback, vars) => String(fallback || '').replace(/\{(\w+)\}/g, (_, n) => vars?.[n] ?? ''),
    isListVisible: () => true,
    saveListScroll() {},
    boardPath: p => p,
    hostIcon: () => makeNode('span'),
    hostLabel: h => String(h || ''),
    currentActiveComputerId: () => activeNodeId,
    setActiveNodeId: next => { activeNodeId = next; },
    compactTokens: n => n >= 1000 ? (n / 1000).toFixed(1) + 'K' : String(n),
    durationText: ms => Math.round(ms / 1000) + 's',
    navigateToTask: id => navigated.push(id),
    openNewTask: preset => newTaskCalls.push(preset),
    archiveScope: () => 'local',
    archiveOverrideKey: (s, id) => s + ':' + id,
    applyPendingArchiveOverrides: items => items,
    readAllPendingScopes: new Set(),
    failedSessionTitleDrafts: new Map(),
    copyText: async txt => { copied.push(txt); return true; },
  };
  vm.createContext(scope);
  vm.runInContext(legacy('task-row.js'), scope);
  vm.runInContext(legacy('task-list.js'), scope);
  vm.runInContext(legacy('task-view.js'), scope);
  return {scope, byId, modeButtons, copied, navigated, newTaskCalls, storage};
}

test('built page includes group list mode button and detail-topic-bar mount', () => {
  const html = page();
  assert.match(html, /data-mode="group"[^>]*id="list-mode-group"/);
  assert.match(html, /id="detail-topic-bar"/);
});

test('per-node listMode memory and smart default group selection (>=40% and >=2 grouped sessions)', () => {
  const {scope} = setup({nodeId: 'local'});
  const currentMode = () => vm.runInContext('listMode', scope);
  const localRepoTasks = [
    {session_id: 'l-1', provider: 'codex', project_name: 'tower', title: '修 Bug', status: 'completed', updated_at: 100},
    {session_id: 'l-2', provider: 'codex', project_name: 'tower', title: '加单测', status: 'completed', updated_at: 200},
    {session_id: 'l-3', provider: 'codex', project_name: 'tower', title: '写文档', status: 'completed', updated_at: 300},
  ];
  scope.tasks = localRepoTasks;
  scope.renderList();
  assert.equal(currentMode(), 'recent', 'local code repo stays in recent mode by default');

  scope.setListMode('project');
  assert.equal(currentMode(), 'project');

  const remoteGroupTasks = [
    {session_id: 'r-1', provider: 'claude', group_id: 'oc_g1', group_name: '研发群', source_kind: 'feishu_group', title: '排查 A', status: 'completed', updated_at: 100},
    {session_id: 'r-2', provider: 'claude', group_id: 'oc_g2', group_name: '运维群', source_kind: 'feishu_group', title: '排查 B', status: 'completed', updated_at: 200},
    {session_id: 'r-3', provider: 'claude', project_name: 'misc', title: '本地会话', status: 'completed', updated_at: 50},
  ];
  scope.setActiveNodeId('feishu-box');
  scope.restoreNodeListMode('feishu-box', remoteGroupTasks);
  assert.equal(currentMode(), 'group', 'remote node with >=40% and >=2 grouped tasks auto-defaults to group');

  assert.equal(scope.shouldAutoGroupListMode([
    {session_id: 'x-1', group_id: 'oc_1', status: 'completed'},
    {session_id: 'x-2', status: 'completed'},
  ]), false);
  assert.equal(scope.shouldAutoGroupListMode([
    {session_id: 'y-1', group_id: 'oc_1', status: 'completed'},
    {session_id: 'y-2', source_kind: 'feishu_dm', status: 'completed'},
    {session_id: 'y-3', status: 'completed'},
    {session_id: 'y-4', status: 'completed'},
    {session_id: 'y-5', status: 'completed'},
    {session_id: 'y-6', status: 'completed'},
  ]), false);

  scope.setListMode('recent');
  scope.setActiveNodeId('local');
  scope.restoreNodeListMode('local', localRepoTasks);
  assert.equal(currentMode(), 'project', 'local node restores its own explicit project mode');
  scope.setActiveNodeId('feishu-box');
  scope.restoreNodeListMode('feishu-box', remoteGroupTasks);
  assert.equal(currentMode(), 'recent', 'remote node remembers its own explicit recent mode');
});

test('group mode attention ordering, quick filters, adaptive single/multi-topic tree & default expand policy', () => {
  const {scope, byId} = setup();
  scope.tasks = [
    {
      session_id: '11111111-1111-4111-8111-111111111111',
      provider: 'codex', project_name: 'group', project_root: '/work/group',
      title: '【研发值班群】登录鉴权排查', status: 'completed', updated_at: 200,
      group_id: 'oc_group_alpha', group_name: '研发值班群，',
      topic_key: 'auth_bug', topic_title: '【研发值班群，】登录鉴权排查',
      source_kind: 'feishu_group', summary_one_liner: '定位到 token 刷新竞态。',
    },
    {
      session_id: '22222222-2222-4222-8222-222222222222',
      provider: 'claude', project_name: 'group', project_root: '/work/group',
      title: '运维告警群 · DevBox 内存排查', status: 'running', updated_at: 500,
      group_id: 'oc_group_beta', group_name: '运维告警群',
      topic_key: 'oom_check', topic_title: '运维告警群 · DevBox 内存排查',
      source_kind: 'feishu_group', summary_one_liner: '正在采集 RSS 趋势。',
    },
    {
      session_id: '44444444-4444-4444-8444-444444444444',
      provider: 'claude', project_name: 'group',
      title: '【发布群】灰度审批', status: 'running', pending_approvals: 1, updated_at: 150,
      group_id: 'oc_group_release', group_name: '发布群,',
      topic_title: '【发布群】灰度审批', source_kind: 'feishu_group',
    },
    {
      session_id: '55555555-5555-4555-8555-555555555555',
      provider: 'claude', project_name: 'group',
      title: '发布群 · 历史回滚检查', status: 'completed', updated_at: 120,
      group_id: 'oc_group_release', group_name: '发布群',
      topic_title: '发布群 · 历史回滚检查', source_kind: 'feishu_group',
    },
    {
      session_id: '66666666-6666-4666-8666-666666666666',
      provider: 'codex', project_name: 'dm',
      title: '历史讨论一', status: 'completed', unread: false, updated_at: 90,
      group_id: 'oc_group_history', group_name: '历史归档群',
      topic_title: '历史讨论一', source_kind: 'feishu_group',
    },
    {
      session_id: '77777777-7777-4777-8777-777777777777',
      provider: 'codex', project_name: 'dm',
      title: '历史讨论二', status: 'completed', unread: false, updated_at: 80,
      group_id: 'oc_group_history', group_name: '历史归档群',
      topic_title: '历史讨论二', source_kind: 'feishu_group',
    },
    {
      session_id: '33333333-3333-4333-8333-333333333333',
      provider: 'codex', project_name: 'docs', project_root: '/work/docs',
      title: '独立手动会话', status: 'completed', unread: true, updated_at: 100,
    },
  ];

  scope.setListMode('group');
  const listEl = byId.get('list');

  const statusSlot = byId.get('status-filters-slot');
  const quickBtns = statusSlot.querySelectorAll('.group-quick-filter');
  assert.equal(listEl.querySelectorAll('.group-quick-filter').length, 0);
  assert.equal(listEl.querySelector('.group-active-filter-bar'), null);
  assert.deepEqual(quickBtns.map(b => b.dataset.quickFilter), ['all', 'pending', 'running', 'unread']);
  assert.equal(quickBtns[0].querySelector('.filter-count').textContent, '7');
  assert.equal(quickBtns[1].querySelector('.filter-count').textContent, '1');
  assert.equal(quickBtns[2].querySelector('.filter-count').textContent, '1');
  assert.equal(quickBtns[3].querySelector('.filter-count').textContent, '1');

  const attention = listEl.querySelector('.group-section-attention');
  assert.ok(attention, 'attention section rendered');
  assert.equal(attention.querySelector('.group-section-title').textContent, '需关注 · 优先处理');
  const attentionGroupIds = attention.children.slice(1).map(el => el.dataset.groupId);
  assert.deepEqual(attentionGroupIds, ['oc_group_release', 'oc_group_beta']);

  const betaCard = attention.children[2];
  assert.ok(betaCard.classList.contains('chat-single-wrap'));
  assert.equal(betaCard.querySelector('.chat-group-name').textContent, '运维告警群');
  assert.equal(betaCard.querySelector('.chat-topic-title').textContent, 'DevBox 内存排查');
  assert.equal(betaCard.querySelector('.chat-topic-summary').textContent, '正在采集 RSS 趋势。');

  const releaseGroup = attention.children[1];
  assert.ok(releaseGroup.classList.contains('chat-multi-group'));
  assert.equal(releaseGroup.classList.contains('collapsed'), false);
  assert.equal(releaseGroup.querySelector('.chat-group-name').textContent, '发布群');
  const releaseSubtitles = releaseGroup.querySelectorAll('.chat-subtopic-title').map(n => n.textContent);
  assert.deepEqual(releaseSubtitles, ['灰度审批', '历史回滚检查']);

  const chats = listEl.querySelector('.group-section-chats');
  assert.ok(chats, 'regular chats section rendered');
  const historyGroup = chats.querySelectorAll('.chat-multi-group').find(el => el.dataset.groupId === 'oc_group_history');
  assert.ok(historyGroup);
  assert.equal(historyGroup.classList.contains('collapsed'), true);
  assert.equal(historyGroup.querySelector('.chat-subtopics'), null);
  historyGroup.querySelector('.chat-group-head').dispatch('click');
  const expandedHistory = listEl.querySelectorAll('.chat-multi-group').find(el => el.dataset.groupId === 'oc_group_history');
  assert.equal(expandedHistory.classList.contains('collapsed'), false);
  assert.equal(expandedHistory.querySelectorAll('.chat-subtopic-row').length, 2);

  const alphaCard = listEl.querySelectorAll('.chat-single-wrap').find(el => el.dataset.groupId === 'oc_group_alpha');
  assert.equal(alphaCard.querySelector('.chat-group-name').textContent, '研发值班群');
  assert.equal(alphaCard.querySelector('.chat-topic-title').textContent, '登录鉴权排查');
  assert.equal(scope.tasks[0].group_name, '研发值班群，', 'original group_name preserved');
  assert.equal(scope.tasks[0].topic_title, '【研发值班群，】登录鉴权排查', 'original topic_title preserved');

  const ungroupedSec = listEl.querySelector('.topic-group-ungrouped');
  assert.ok(ungroupedSec);
  assert.equal(ungroupedSec.querySelector('.project-name').textContent, '其他 / 本地会话');
  assert.equal(ungroupedSec.querySelectorAll('.task-swipe').length, 1);

  scope.setGroupQuickFilter('pending');
  assert.deepEqual(
    listEl.querySelectorAll('.task-swipe').map(el => el.dataset.sessionId),
    ['44444444-4444-4444-8444-444444444444']
  );
  scope.setGroupQuickFilter('all');

  // Filter to a single group.
  scope.setGroupFilter('oc_group_alpha');
  const alphaRows = listEl.querySelectorAll('.task-swipe');
  assert.equal(alphaRows.length, 1);
  assert.equal(alphaRows[0].dataset.sessionId, '11111111-1111-4111-8111-111111111111');
  assert.equal(alphaRows[0].querySelector('.task-title').textContent, '登录鉴权排查');
  assert.ok(statusSlot.querySelector('.group-active-filter-bar'));
  assert.ok(statusSlot.querySelector('.group-active-filter-clear'));
  assert.equal(listEl.querySelector('.group-active-filter-bar'), null);

  // Search matches topic metadata too.
  scope.setGroupFilter('');
  assertTreeStrictCsp(listEl.querySelector('.group-section-attention'));
  assertTreeStrictCsp(listEl.querySelector('.group-section-chats'));
  assert.equal(scope.matchesTaskSearch(scope.tasks[0], '值班群 竞态'), true);
  assert.equal(scope.matchesTaskSearch(scope.tasks[0], 'oom_check'), false);

  // Backwards compatibility: project mode still groups by project_root.
  scope.setListMode('project');
  assert.equal(statusSlot.querySelectorAll('.group-quick-filter').length, 0);
  assert.equal(listEl.querySelectorAll('.group-quick-filter').length, 0);
  const projectGroups = listEl.querySelectorAll('.project-group');
  assert.ok(projectGroups.length >= 2);
});

test('grouped task rows suppress placeholder dir names, api dispatch badge, and token/duration noise', () => {
  const {scope} = setup();
  const grouped = {
    session_id: '11111111-1111-4111-8111-111111111111',
    provider: 'claude',
    project_name: 'group',
    group_id: 'oc_group_alpha',
    group_name: '研发群，',
    topic_title: '【研发群】排查告警',
    title: '【研发群】排查告警',
    status: 'completed',
    updated_at: 200,
    last_turn_tokens: 12500,
    last_turn_duration_ms: 9000,
    dispatch_source: {kind: 'api', caller: 'bridge'},
  };
  const row = scope.taskRow(grouped);
  assert.ok(row.classList.contains('has-group-meta'));
  assert.equal(row.querySelector('.task-title').textContent, '排查告警');
  assert.equal(row.querySelector('.proj-tag'), null, 'placeholder project name "group" hidden');
  assert.equal(row.querySelector('.task-dispatch-tag'), null, 'redundant 接口派发 badge hidden');
  assert.equal(row.querySelector('.task-meta-info'), null, 'token/duration hidden from left row');

  const localTask = {
    session_id: '33333333-3333-4333-8333-333333333333',
    provider: 'codex',
    project_name: 'SessionBoard',
    title: '重构路由',
    status: 'completed',
    updated_at: 200,
    last_turn_tokens: 8400,
    last_turn_duration_ms: 5000,
    dispatch_source: {kind: 'api', caller: 'cli'},
  };
  const localRow = scope.taskRow(localTask);
  assert.equal(localRow.querySelector('.proj-tag').textContent, 'SessionBoard');
  assert.equal(localRow.querySelector('.task-dispatch-tag').textContent, '接口派发');
  assert.match(localRow.querySelector('.task-meta-info').textContent, /8\.4K/);

  const sidebarCss = fs.readFileSync(path.resolve(__dirname, '../web/src/styles/sidebar.css'), 'utf8');
  assert.match(sidebarCss, /\.task\.has-group-meta\.selected:not\(:hover\):not\(:focus-within\)\s+\.row-actions\{display:none\}/);
});

test('detail topic bar shows breadcrumb, metrics, safe source_url, sibling switcher, new topic button and strict CSP', async () => {
  const {scope, byId, copied, navigated, newTaskCalls} = setup();
  const siblingA = {
    session_id: '11111111-1111-4111-8111-111111111111',
    provider: 'claude',
    cwd: '/work/feishu-workspace',
    group_id: 'oc_group_alpha', group_name: '研发值班群，',
    topic_key: 'auth_bug', topic_title: '【研发值班群】登录鉴权排查',
    source_kind: 'feishu_group', summary_one_liner: '已完成修复验证。',
    source_url: 'https://applink.feishu.cn/client/chat/open?openChatId=oc_group_alpha',
    last_turn_tokens: 14200, last_turn_duration_ms: 12000,
    status: 'completed', updated_at: 300,
  };
  const siblingB = {
    session_id: '22222222-2222-4222-8222-222222222222',
    provider: 'claude',
    cwd: '/work/feishu-workspace',
    group_id: 'oc_group_alpha', group_name: '研发值班群',
    topic_title: '研发值班群 · 内存泄漏排查',
    source_kind: 'feishu_group',
    status: 'running', updated_at: 250,
  };
  scope.tasks = [siblingA, siblingB];
  scope.renderDetailTopicBar(siblingA);
  const bar = byId.get('detail-topic-bar');
  assert.equal(bar.hidden, false);
  assertTreeStrictCsp(bar);
  assert.equal(bar.querySelector('.detail-topic-group').textContent, '研发值班群');
  assert.equal(bar.querySelector('.detail-topic-source').textContent, '飞书群');
  assert.equal(bar.querySelector('.detail-topic-title').textContent, '登录鉴权排查');
  assert.equal(bar.querySelector('.detail-topic-summary').textContent, '已完成修复验证。');
  assert.equal(bar.querySelector('.detail-topic-metrics').textContent, '14.2K · 12s');

  const extLink = bar.querySelector('.detail-topic-source-link');
  assert.ok(extLink);
  assert.equal(extLink.href, siblingA.source_url);
  assert.equal(extLink.target, '_blank');
  assert.equal(extLink.rel, 'noopener noreferrer');
  assert.equal(extLink.textContent, '↗ 打开原对话');

  const newBtn = bar.querySelector('.detail-topic-new-btn');
  assert.ok(newBtn);
  newBtn.dispatch('click');
  assert.equal(newTaskCalls.length, 1);
  assert.equal(newTaskCalls[0].root, '/work/feishu-workspace');
  assert.equal(newTaskCalls[0].topicMeta.group_id, 'oc_group_alpha');
  assert.equal(newTaskCalls[0].topicMeta.group_name, '研发值班群');

  const pills = bar.querySelectorAll('.detail-topic-pill');
  assert.equal(pills.length, 2);
  const siblingBPill = pills.find(p => p.dataset.sessionId === siblingB.session_id);
  assert.equal(siblingBPill.querySelector('.detail-topic-pill-text').textContent, '内存泄漏排查');
  siblingBPill.dispatch('click');
  assert.deepEqual(navigated, [siblingB.session_id]);

  const copyBtn = bar.querySelector('#detail-topic-copy-id');
  assert.ok(copyBtn);
  copyBtn.dispatch('click');
  await new Promise(r => setImmediate(r));
  assert.deepEqual(copied, ['11111111-1111-4111-8111-111111111111']);

  scope.renderDetailTopicBar({...siblingA, session_id: '88888888-8888-4888-8888-888888888888', source_url: 'javascript:alert(1)'});
  assert.equal(bar.querySelector('.detail-topic-source-link'), null);
  scope.renderDetailTopicBar({...siblingA, session_id: '99999999-9999-4999-8999-999999999999', source_url: 'https://feishu.cn/open?access_token=leak'});
  assert.equal(bar.querySelector('.detail-topic-source-link'), null);

  scope.tasks = [siblingA];
  scope.renderDetailTopicBar({...siblingA, session_id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'});
  assert.equal(bar.querySelector('.detail-topic-switcher'), null);

  // Non-grouped session hides the bar cleanly.
  scope.renderDetailTopicBar({session_id: '33333333-3333-4333-8333-333333333333', title: '普通会话'});
  assert.equal(bar.hidden, true);
});

test('mobile group chat typography rules, top bar merge, and detail-topic-bar mobile CSS', () => {
  const mobileCss = fs.readFileSync(path.resolve(__dirname, '../web/src/styles/mobile.css'), 'utf8');
  const sidebarCss = fs.readFileSync(path.resolve(__dirname, '../web/src/styles/sidebar.css'), 'utf8');
  assert.match(mobileCss, /\.chat-group-name\{[^}]*font-size:14\.5px;[^}]*font-weight:620/);
  assert.match(mobileCss, /\.task\.chat-card \.chat-topic-title\.task-title[^}]*\{[^}]*font-size:12\.5px;[^}]*font-weight:420/);
  assert.match(mobileCss, /\.task\.chat-card,\.task\.chat-single-card\{[^}]*padding:10px 14px/);
  assert.match(mobileCss, /\.task\.chat-subtopic-row\{[^}]*padding:7px 10px/);
  assert.match(mobileCss, /\.task\.chat-subtopic-row \.chat-subtopic-title\.task-title\{[^}]*font-size:13px;[^}]*font-weight:500/);
  assert.match(mobileCss, /\.listlabel\{[^}]*flex-direction:row;[^}]*justify-content:space-between/);
  assert.match(mobileCss, /\.view-bar\{display:contents\}/);
  assert.match(mobileCss, /\.group-quick-filters\{[^}]*flex-wrap:nowrap;[^}]*overflow-x:auto;[^}]*scrollbar-width:none/);
  assert.match(mobileCss, /\.group-quick-filter\{[^}]*height:26px/);
  assert.match(mobileCss, /\.chat-avatar\{width:36px;height:36px;border-radius:10px\}/);
  assert.match(mobileCss, /\.detail-topic-group\{[^}]*text-overflow:ellipsis;white-space:nowrap/);
  assert.match(mobileCss, /\.detail-topic-switcher-list\{[^}]*overflow-x:auto/);
  assert.match(sidebarCss, /\.chat-avatar-group\{background:#EFF6FF/);
  assert.match(sidebarCss, /\.chat-avatar-small\{background:#EEF2FF/);
  assert.match(sidebarCss, /\.chat-avatar-dm\{background:#F3E8FF/);
  assert.match(sidebarCss, /\.chat-avatar\.is-pending\{background:#FFFBEB/);
});

test('group cards unify time in line1 right, dedupe expanded multi-topic preview, use vector avatars & unified 待确认 wording', () => {
  const {scope, byId} = setup();
  scope.tasks = [
    {
      session_id: '[ph_PASSWORD_12_ph]',
      provider: 'claude', status: 'running', pending_approvals: 2, updated_at: 600,
      group_id: 'oc_single_pending', group_name: '厂商策略审批群',
      topic_title: '配额申请单', source_kind: 'feishu_group',
      summary_one_liner: '等待确认配额放宽上限。',
    },
    {
      session_id: '[ph_PASSWORD_13_ph]',
      provider: 'claude', status: 'completed', unread: true, updated_at: 520,
      group_id: 'oc_small_multi', group_name: '薛方岗, 蔡书文, 段磊, 姜玲等6人',
      topic_title: '话题甲', source_kind: 'feishu_group',
    },
    {
      session_id: '[ph_PASSWORD_14_ph]',
      provider: 'claude', status: 'completed', unread: true, updated_at: 510,
      group_id: 'oc_small_multi', group_name: '薛方岗, 蔡书文, 段磊, 姜玲等6人',
      topic_title: '话题乙', source_kind: 'feishu_group',
    },
    {
      session_id: '[ph_PASSWORD_15_ph]',
      provider: 'claude', status: 'completed', unread: false, updated_at: 400,
      group_id: 'oc_dm_one', group_name: '张文泽',
      topic_title: '私聊对齐方案', source_kind: 'feishu_dm',
    },
    {
      session_id: '[ph_PASSWORD_16_ph]',
      provider: 'claude', status: 'completed', unread: false, updated_at: 320,
      group_id: 'oc_collapsed_multi', group_name: '普通研发群',
      topic_title: '历史话题一', source_kind: 'feishu_group',
    },
    {
      session_id: '[ph_PASSWORD_17_ph]',
      provider: 'claude', status: 'completed', unread: false, updated_at: 310,
      group_id: 'oc_collapsed_multi', group_name: '普通研发群',
      topic_title: '历史话题二', source_kind: 'feishu_group',
    },
  ];

  scope.setListMode('group');
  const listEl = byId.get('list');
  assertTreeStrictCsp(listEl);

  // 1) Single-topic card with pending_approvals uses unified 待确认 wording (never 待审批),
  //    puts time at line1 right, status pill at line2 right, and renders amber pending vector avatar.
  const singlePending = listEl.querySelectorAll('.chat-single-wrap').find(el => el.dataset.groupId === 'oc_single_pending');
  assert.ok(singlePending);
  const singleLine1 = singlePending.querySelector('.chat-card-line1');
  const singleLine2 = singlePending.querySelector('.chat-card-line2');
  assert.ok(singleLine1.querySelector('.chat-time'), 'single card time is in line1');
  assert.equal(singleLine1.querySelector('.chat-status-pill'), null, 'single card status pill moved to line2');
  const singlePill = singleLine2.querySelector('.chat-status-pill');
  assert.ok(singlePill);
  assert.ok(singlePill.classList.contains('is-pending'));
  assert.equal(singlePill.textContent, '待确认 2');
  assert.ok(!singlePill.textContent.includes('待审批'));
  const pendingAvatar = singlePending.querySelector('.chat-avatar');
  assert.ok(pendingAvatar.classList.contains('is-pending'));
  assert.ok(pendingAvatar.querySelector('svg.chat-avatar-icon'));
  const pendingDot = pendingAvatar.querySelector('.chat-avatar-dot');
  assert.ok(pendingDot && pendingDot.classList.contains('is-pending'));
  assert.equal(pendingAvatar.querySelector('.chat-avatar-glyph'), null);

  // 2) Expanded multi-topic member-list group hides line2 duplicate preview, keeps time in line1 right,
  //    replaces bright green "2 未读" pill with compact numeric badge, and uses small-group vector avatar.
  const expandedMulti = listEl.querySelectorAll('.chat-multi-group').find(el => el.dataset.groupId === 'oc_small_multi');
  assert.ok(expandedMulti.classList.contains('is-expanded'));
  const expHead = expandedMulti.querySelector('.chat-group-head');
  assert.equal(expHead.querySelector('.chat-card-line2'), null, 'expanded multi-topic head hides duplicate line2 preview');
  const expRight = expHead.querySelector('.chat-card-line1').querySelector('.chat-card-right');
  assert.ok(expRight.querySelector('.chat-time'), 'expanded multi-topic time stays in line1 right');
  assert.equal(expRight.children[expRight.children.length - 1].classList.contains('chat-time'), true);
  assert.equal(expHead.querySelector('.chat-unread-pill'), null, 'legacy bright green unread pill removed');
  assert.equal(expHead.querySelector('.chat-unread-badge').textContent, '2');
  assert.ok(expandedMulti.querySelector('.chat-avatar').classList.contains('chat-avatar-small'));
  assert.ok(expandedMulti.querySelector('svg.chat-avatar-icon'));

  // 3) Collapsed multi-topic group shows time in line1 right and preview + topic count pill in line2.
  const collapsedMulti = listEl.querySelectorAll('.chat-multi-group').find(el => el.dataset.groupId === 'oc_collapsed_multi');
  assert.ok(collapsedMulti.classList.contains('collapsed'));
  const colHead = collapsedMulti.querySelector('.chat-group-head');
  assert.ok(colHead.querySelector('.chat-card-line1').querySelector('.chat-time'), 'collapsed multi-topic time stays in line1 right');
  const colLine2 = colHead.querySelector('.chat-card-line2');
  assert.ok(colLine2, 'collapsed multi-topic shows line2 preview');
  assert.equal(colLine2.querySelector('.chat-latest-preview').textContent, '历史话题一');
  assert.ok(colLine2.querySelector('.chat-topic-count-pill').textContent.includes('2 话题'));
  assert.ok(collapsedMulti.querySelector('.chat-avatar').classList.contains('chat-avatar-group'));

  // 4) DM uses dm vector avatar.
  const dmCard = listEl.querySelectorAll('.chat-single-wrap').find(el => el.dataset.groupId === 'oc_dm_one');
  assert.ok(dmCard.querySelector('.chat-avatar').classList.contains('chat-avatar-dm'));
  assert.ok(dmCard.querySelector('svg.chat-avatar-icon'));
});

test('legacy dirty title cleaning handles truncated bracket group prefixes, multi-separators, and placeholder summary fallback', () => {
  const {scope, byId} = setup();

  // 1) Truncated bracket prefix with trailing comma in member-list group name
  const t1 = {
    session_id: '[ph_PASSWORD_18_ph]',
    group_id: 'oc_dirty_1',
    group_name: '薛方岗, 蔡书文, 段磊, 姜玲等6人',
    topic_title: '【薛方岗, 蔡书文, 段磊,】抖音鸿蒙206过滤白名单排查',
  };
  assert.equal(scope.cleanTopicTitle(t1), '抖音鸿蒙206过滤白名单排查');
  assert.equal(t1.topic_title, '【薛方岗, 蔡书文, 段磊,】抖音鸿蒙206过滤白名单排查', 'original field untouched');

  // Non-matching bracket tag is preserved
  assert.equal(
    scope.cleanTopicTitle({group_name: '研发值班群', topic_title: '【紧急】接口超时排查'}),
    '【紧急】接口超时排查'
  );
  // Short prefixes (<4 effective chars) and business tags must NOT be stripped
  assert.equal(
    scope.cleanTopicTitle({group_name: '研发值班群', topic_title: '【研发】接口超时排查'}),
    '【研发】接口超时排查'
  );
  assert.equal(
    scope.cleanTopicTitle({group_name: '研发值班群', topic_title: '【研发值】接口超时排查'}),
    '【研发值】接口超时排查'
  );
  assert.equal(
    scope.cleanTopicTitle({group_name: '小米厂商quota策略咨询', topic_title: '【小米】策略调整'}),
    '【小米】策略调整'
  );
  // Exact short group name match is still stripped cleanly
  assert.equal(
    scope.cleanTopicTitle({group_name: '发布群', topic_title: '【发布群】灰度审批'}),
    '灰度审批'
  );

  // 2) Repeated group name with diverse separators and arbitrary whitespace
  for (const sep of [' · ', '・', ' • ', ' | ', ': ', '：', ' - ', ' — ']) {
    const cleaned = scope.cleanTopicTitle({
      group_name: '小米厂商quota策略咨询',
      topic_title: '小米厂商quota策略咨询' + sep + '张文泽 咨询',
    });
    assert.equal(cleaned, '张文泽 咨询', 'separator failed: ' + JSON.stringify(sep));
  }

  // 3) Generic placeholder titles or titles equal to group name fall back to cleaned summary_one_liner
  for (const placeholder of ['核心结论', '结论', '排查结论', '核查结论', '私下研判', '摘要', '小米厂商quota策略咨询']) {
    const cleaned = scope.cleanTopicTitle({
      group_name: '小米厂商quota策略咨询',
      topic_title: placeholder,
      summary_one_liner: '结论（暂交私下研判，待确认）：小米侧配额已放宽至 200w，观察明日到达率。',
    });
    assert.equal(cleaned, '小米侧配额已放宽至 200w，观察明日到达率', 'placeholder failed: ' + placeholder);
  }

  // When single card falls back title from summary_one_liner, line2 does not duplicate the summary after "·"
  scope.tasks = [{
    session_id: '[ph_PASSWORD_19_ph]',
    provider: 'claude', status: 'completed', updated_at: 700,
    group_id: 'oc_placeholder_card', group_name: '小米厂商quota策略咨询',
    topic_title: '核心结论', source_kind: 'feishu_group',
    summary_one_liner: '结论（暂交私下研判）：小米侧配额已放宽至 200w',
  }];
  scope.setListMode('group');
  const card = byId.get('list').querySelector('.chat-single-wrap');
  assert.equal(card.querySelector('.chat-topic-title').textContent, '小米侧配额已放宽至 200w');
  assert.equal(card.querySelector('.chat-topic-summary'), null, 'does not duplicate fallback summary in line2');
});

