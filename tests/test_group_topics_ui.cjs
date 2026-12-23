// Frontend tests for Phase 2: group -> topic filter switching, detail topic bar & copy session_id, and project mode compatibility.
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const {legacy, page} = require('./harness/frontend.cjs');

function makeNode(tag, id = '') {
  const listeners = new Map();
  const classes = new Set();
  const attrs = new Map();
  const node = {
    tagName: tag.toUpperCase(),
    id,
    hidden: false,
    disabled: false,
    title: '',
    textContent: '',
    innerHTML: '',
    value: '',
    dataset: {},
    style: {},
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
    setAttribute(k, v) { attrs.set(k, String(v)); if (k === 'id') node.id = String(v); },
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

function setup() {
  const byId = new Map();
  for (const id of [
    'list', 'list-label', 'list-quick-utils', 'host-filters-slot', 'integrator-dock',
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
  const scope = {
    console, Map, Set, Date, JSON, Math, Array, Object, Number, String, Boolean, RegExp, Intl,
    setTimeout, clearTimeout,
    localStorage: {
      getItem: k => storage.has(k) ? storage.get(k) : null,
      setItem: (k, v) => storage.set(k, String(v)),
    },
    matchMedia: () => ({matches: false}),
    document: {
      createElement: tag => makeNode(tag),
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
    promptTime: t => Number(t?.updated_at || t?.last_activity_at || t?.created_at || 0),
    activityTime: t => Number(t?.last_activity_at || t?.updated_at || t?.created_at || 0),
    hostIcon: () => makeNode('span'),
    hostLabel: h => String(h || ''),
    taskRow(task) {
      const a = makeNode('a');
      a.className = 'task';
      a.dataset.sessionId = task.session_id;
      const top = makeNode('div'); top.className = 'task-top';
      const title = makeNode('span'); title.className = 'task-title'; title.textContent = task.title || '';
      const time = makeNode('span'); time.className = 'task-time';
      top.append(title, time);
      const bottom = makeNode('div'); bottom.className = 'task-bottom';
      a.append(top, bottom);
      return a;
    },
    cleanTaskTitle: task => task.custom_title || task.title || '未命名任务',
    archiveScope: () => 'local',
    archiveOverrideKey: (s, id) => s + ':' + id,
    applyPendingArchiveOverrides: items => items,
    readAllPendingScopes: new Set(),
    failedSessionTitleDrafts: new Map(),
    copyText: async txt => { copied.push(txt); return true; },
  };
  vm.createContext(scope);
  vm.runInContext(legacy('task-list.js'), scope);
  vm.runInContext(legacy('task-view.js'), scope);
  return {scope, byId, modeButtons, copied};
}

test('built page includes group list mode button and detail-topic-bar mount', () => {
  const html = page();
  assert.match(html, /data-mode="group"[^>]*id="list-mode-group"/);
  assert.match(html, /id="detail-topic-bar"/);
});

test('group mode filters by group -> topic while keeping project mode intact', () => {
  const {scope, byId} = setup();
  scope.tasks = [
    {
      session_id: '11111111-1111-4111-8111-111111111111',
      provider: 'codex', project_name: 'tower', project_root: '/work/tower',
      title: '原始标题 A', status: 'completed', updated_at: 200,
      group_id: 'oc_group_alpha', group_name: '研发值班群',
      topic_key: 'auth_bug', topic_title: '登录鉴权排查',
      source_kind: 'feishu_group', summary_one_liner: '定位到 token 刷新竞态。',
    },
    {
      session_id: '22222222-2222-4222-8222-222222222222',
      provider: 'claude', project_name: 'tower', project_root: '/work/tower',
      title: '原始标题 B', status: 'running', updated_at: 300,
      group_id: 'oc_group_beta', group_name: '运维告警群',
      topic_key: 'oom_check', topic_title: 'DevBox 内存排查',
      source_kind: 'feishu_group', summary_one_liner: '正在采集 RSS 趋势。',
    },
    {
      session_id: '33333333-3333-4333-8333-333333333333',
      provider: 'codex', project_name: 'docs', project_root: '/work/docs',
      title: '独立手动会话', status: 'completed', updated_at: 100,
    },
  ];

  // Switch to group mode.
  scope.setListMode('group');
  const listEl = byId.get('list');
  const groupBtns = listEl.querySelectorAll('.group-filter');
  assert.equal(groupBtns.length, 3, 'All groups + 2 named groups');
  assert.equal(listEl.querySelectorAll('.topic-group').length, 3, '2 named groups + ungrouped');
  const summaries = listEl.querySelectorAll('.task-topic-summary-text').map(n => n.textContent);
  assert.ok(summaries.includes('定位到 token 刷新竞态。'));
  assert.ok(summaries.includes('正在采集 RSS 趋势。'));

  // Filter to a single group.
  scope.setGroupFilter('oc_group_alpha');
  const alphaRows = listEl.querySelectorAll('.task-swipe');
  assert.equal(alphaRows.length, 1);
  assert.equal(alphaRows[0].dataset.sessionId, '11111111-1111-4111-8111-111111111111');
  assert.equal(alphaRows[0].querySelector('.task-title').textContent, '登录鉴权排查');

  // Search matches topic metadata too.
  scope.setGroupFilter('');
  assert.equal(scope.matchesTaskSearch(scope.tasks[0], '值班群 竞态'), true);
  assert.equal(scope.matchesTaskSearch(scope.tasks[0], 'oom_check'), false);

  // Backwards compatibility: project mode still groups by project_root.
  scope.setListMode('project');
  assert.equal(listEl.querySelectorAll('.group-filter').length, 0);
  const projectGroups = listEl.querySelectorAll('.project-group');
  assert.equal(projectGroups.length, 2, 'tower + docs project groups');
});

test('detail topic bar shows group/topic/summary and copies full session_id', async () => {
  const {scope, byId, copied} = setup();
  const groupedTask = {
    session_id: '11111111-1111-4111-8111-111111111111',
    group_id: 'oc_group_alpha', group_name: '研发值班群',
    topic_key: 'auth_bug', topic_title: '登录鉴权排查',
    source_kind: 'feishu_group', summary_one_liner: '已完成修复验证。',
  };
  scope.renderDetailTopicBar(groupedTask);
  const bar = byId.get('detail-topic-bar');
  assert.equal(bar.hidden, false);
  assert.equal(bar.querySelector('.detail-topic-group').textContent, '研发值班群');
  assert.equal(bar.querySelector('.detail-topic-source').textContent, '飞书群');
  assert.equal(bar.querySelector('.detail-topic-title').textContent, '登录鉴权排查');
  assert.equal(bar.querySelector('.detail-topic-summary').textContent, '已完成修复验证。');

  const copyBtn = bar.querySelector('#detail-topic-copy-id');
  assert.ok(copyBtn);
  copyBtn.dispatch('click');
  await new Promise(r => setImmediate(r));
  assert.deepEqual(copied, ['11111111-1111-4111-8111-111111111111']);

  // Non-grouped session hides the bar cleanly.
  scope.renderDetailTopicBar({session_id: '33333333-3333-4333-8333-333333333333', title: '普通会话'});
  assert.equal(bar.hidden, true);
});

