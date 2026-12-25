'use strict';

const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {resolve} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');
const {legacy, page} = require('./harness/frontend.cjs');

function fixture({mobile = true, wide = !mobile, observe = true, detailActions = true, empty = false, storage = new Map(), staticWorktree = false} = {}) {
  const nodes = new Map();
  const document = {activeElement: null};
  const readyListeners = new Map();
  let mutationObserver;

  function element(tag, id = '', hidden = false) {
    const classes = new Set();
    const attributes = new Map();
    const listeners = new Map();
    const children = [];
    return {
      tag, hidden, children, dataset: {}, textContent: '',
      set id(value) { nodes.set(value, this); id = value; },
      get id() { return id; },
      set className(value) { classes.clear(); value.split(' ').forEach(c => classes.add(c)); },
      get firstElementChild() { return children[0]; },
      get nextElementSibling() {
        const siblings = this.parentElement?.children || [];
        return siblings[siblings.indexOf(this) + 1] || null;
      },
      get classList() {
        return {
          add: c => classes.add(c),
          contains: c => classes.has(c),
          toggle(c, force = !classes.has(c)) { if (force) classes.add(c); else classes.delete(c); }
        };
      },
      setAttribute(name, value) { attributes.set(name, value); },
      getAttribute(name) { return attributes.get(name); },
      append(...items) { for (const item of items) this.insertBefore(item, null); },
      prepend(item) { this.insertBefore(item, children[0]); },
      insertBefore(item, sibling) {
        item.parentElement = this;
        children.splice(sibling ? children.indexOf(sibling) : children.length, 0, item);
      },
      contains(item) { return item === this || children.some(child => child.contains(item)); },
      addEventListener(name, listener) {
        if (!listeners.has(name)) listeners.set(name, []);
        listeners.get(name).push(listener);
      },
      fire(name, event) { for (const listener of listeners.get(name) || []) listener(event); },
      click() { if (!this.disabled) this.fire('click', {target: this}); },
      focus() { document.activeElement = this; this.fire('focus'); },
      blur() { document.activeElement = null; },
      querySelector(selector) { return this.matchesForTest?.[selector] || null; },
      querySelectorAll(selector) { return this.matchesForTest?.[selector] || []; },
      closest(selector) {
        if (selector.split(',').some(part => part.startsWith('.') && classes.has(part.slice(1)))) return this;
        return this.parentElement?.closest(selector) || null;
      }
    };
  }

  function add(parent, id, hidden = false) {
    const child = element('div', '', hidden);
    child.id = id;
    parent?.append(child);
    return child;
  }

  const shell = add(null, 'shell');
  shell.classList.add('mobile-detail');
  const sidebar = add(shell, 'sidebar');
  add(sidebar, 'sidebar-collapse-btn');
  const detail = add(shell, 'detail');
  add(detail, 'sidebar-empty-expand-btn', true);
  const head = add(detail, 'detail-head', empty);
  add(head, 'sidebar-expand-btn', true);
  const detailId = add(head, 'detail-id');
  if (detailActions) {
    const actions = add(head, 'detail-actions');
    head.matchesForTest = {'.detail-actions': actions};
    add(actions, 'share-session-btn');
  }
  const worktree = staticWorktree ? add(detail, 'worktree-detail', true) : null;
  const convo = add(detail, 'conversation');
  const area = add(detail, 'composer-area');
  const inner = add(area, 'composer-inner');
  add(inner, 'approval', true);
  add(inner, 'confirmation-review', true);
  add(inner, 'question-panel', true);
  const queue = add(inner, 'queued-panel', true);
  add(queue, 'queued-count').textContent = '0';
  const card = add(inner, 'composer-card');
  const toolbar = add(card, 'composer-toolbar');
  add(toolbar, 'followup-state');
  add(toolbar, 'retry-turn-btn', true);
  add(toolbar, 'reopen-question-btn', true);
  add(card, 'photo-error');
  const form = add(card, 'form');
  add(form, 'photo-input', true);
  const prompt = add(form, 'prompt');
  const composeBar = add(form, 'compose-bar');
  const composeBarLeft = add(composeBar, 'compose-bar-left');
  add(composeBarLeft, 'photo-picker');
  add(composeBar, 'send');

  const queries = {
    mobile: '(max-width:760px)',
    wide: '(min-width:761px)'
  };
  const media = new Map([[queries.mobile, mobile], [queries.wide, wide]].map(([query, matches]) => [query, {
    matches,
    addEventListener(name, listener) { assert.equal(name, 'change'); this.listener = listener; }
  }]));
  document.createElement = tag => element(tag);
  document.createElementNS = (namespace, tag) => {
    assert.equal(namespace, 'http://www.w3.org/2000/svg');
    return element(tag);
  };
  document.querySelectorAll = () => [];
  document.addEventListener = (name, listener) => readyListeners.set(name, listener);
  class Observer {
    constructor(callback) { this.callback = callback; this.targets = new Map(); mutationObserver = this; }
    observe(target, options) { this.targets.set(target, options); }
    disconnect() { this.targets.clear(); }
  }
  const scope = {
    $: id => nodes.get(id),
    document,
    window: {},
    localStorage: {getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value)},
    conversationScroller: {kept: 0, keepBottomIfNear() { this.kept++; }},
    addEventListener() {},
    schedulePromptResize() {},
    matchMedia: query => { assert.ok(media.has(query), query); return media.get(query); },
    MutationObserver: observe ? Observer : undefined,
    selected: 'session-a',
    draft: null,
    currentComputerEpoch: () => 'computer-a'
  };
  vm.runInNewContext(legacy('viewport-bindings.js'), scope);
  readyListeners.get('DOMContentLoaded')();
  return {
    scope, document, shell, area, form, prompt, detail, detailId, inner, convo, nodes, add, worktree,
    keydown(event) { readyListeners.get('keydown')?.(event); },
    mediaChange(matches, mode = 'mobile') {
      const query = media.get(queries[mode]);
      query.matches = matches;
      query.listener();
    },
    deliver(records) { mutationObserver.callback(records); },
    mutate(target, type, attributeName) {
      assert.ok([...mutationObserver.targets].some(([node, options]) => {
        return (node === target || (options.subtree && node.contains(target))) &&
          options[type] && (!attributeName || (!options.attributeFilter || options.attributeFilter.includes(attributeName)));
      }), 'the changed node is observed for this mutation');
      mutationObserver.callback([{target, type, attributeName}]);
    }
  };
}

module.exports = {fixture};

if (require.main === module) {
  const storageKey = 'tower_sidebar_collapsed';
  const collapsedClass = 'is-sidebar-collapsed';

  test('wide sidebar folds, restores keyboard focus and persists the user choice', () => {
    const storage = new Map();
    const {shell, nodes, document, scope} = fixture({mobile: false, storage});
    const close = nodes.get('sidebar-collapse-btn');
    const open = nodes.get('sidebar-expand-btn');
    assert.equal(close.hidden, false);
    assert.equal(close.getAttribute('aria-expanded'), 'true');
    assert.equal(open.hidden, true);

    close.click();
    assert.ok(shell.classList.contains(collapsedClass));
    assert.equal(close.hidden, true);
    assert.equal(open.hidden, false);
    assert.equal(open.getAttribute('aria-expanded'), 'false');
    assert.equal(document.activeElement, open);
    assert.equal(storage.get(storageKey), '1');
    assert.ok(scope.conversationScroller.kept > 0);

    const reloaded = fixture({mobile: false, storage});
    assert.ok(reloaded.shell.classList.contains(collapsedClass));
    assert.equal(reloaded.nodes.get('sidebar-expand-btn').hidden, false);

    open.click();
    assert.equal(shell.classList.contains(collapsedClass), false);
    assert.equal(open.hidden, true);
    assert.equal(close.getAttribute('aria-expanded'), 'true');
    assert.equal(document.activeElement, close);
    assert.equal(storage.get(storageKey), '0');
  });

  test('the empty state offers an opener and shortcuts skip text entry, IME, and narrow layouts', () => {
    const storage = new Map([[storageKey, '1']]);
    const {shell, nodes, document, keydown, mediaChange, mutate} = fixture({mobile: false, empty: true, storage});
    const emptyOpen = nodes.get('sidebar-empty-expand-btn');
    const opener = nodes.get('sidebar-expand-btn');
    const head = nodes.get('detail-head');
    assert.equal(emptyOpen.hidden, false);
    assert.equal(opener.hidden, true);
    head.hidden = false;
    mutate(head, 'attributes', 'hidden');
    assert.equal(emptyOpen.hidden, true);
    assert.equal(opener.hidden, false);
    head.hidden = true;
    mutate(head, 'attributes', 'hidden');
    emptyOpen.click();
    assert.equal(shell.classList.contains(collapsedClass), false);

    let prevented = 0;
    const shortcut = {key: '\\', metaKey: true, preventDefault() { prevented++; }};
    document.activeElement = {matches: selector => selector.includes('textarea')};
    keydown(shortcut);
    document.activeElement = null;
    keydown({...shortcut, isComposing: true});
    assert.equal(prevented, 0);
    keydown(shortcut);
    assert.equal(prevented, 1);
    assert.equal(document.activeElement, emptyOpen);
    assert.ok(shell.classList.contains(collapsedClass));
    keydown({...shortcut, metaKey: false, ctrlKey: true});
    assert.equal(prevented, 2);
    assert.equal(shell.classList.contains(collapsedClass), false);
    keydown(shortcut);

    mediaChange(false, 'wide');
    mediaChange(true);
    assert.equal(shell.classList.contains(collapsedClass), false);
    assert.equal(emptyOpen.hidden, true);
    assert.equal(nodes.get('sidebar-collapse-btn').hidden, true);
    keydown(shortcut);
    assert.equal(prevented, 3);
    assert.equal(storage.get(storageKey), '1');
    nodes.get('mobile-aux-toggle').click();
    assert.ok(shell.classList.contains('mobile-aux-open'));
    mediaChange(false);
    mediaChange(true, 'wide');
    assert.ok(shell.classList.contains(collapsedClass));
    assert.equal(emptyOpen.hidden, false);
  });

  test('blocked browser storage leaves sidebar controls usable', () => {
    const deny = () => { throw new Error('storage unavailable'); };
    const {shell, nodes} = fixture({mobile: false, storage: {get: deny, set: deny}});
    nodes.get('sidebar-collapse-btn').click();
    assert.ok(shell.classList.contains(collapsedClass));
    nodes.get('sidebar-expand-btn').click();
    assert.equal(shell.classList.contains(collapsedClass), false);
  });

  test('wide details combine live Worktree, deployment, team flow, acceptance and async watches in one disclosure', () => {
    const {scope, shell, detail, detailId, nodes, add, worktree, mutate, deliver} = fixture({mobile: false, staticWorktree: true});
    const toggle = nodes.get('detail-info-bar');
    const [summary, action, glyph] = toggle.children;
    const [checkout, flowLabel, acceptanceLabel, watchesLabel] = summary.children;
    assert.equal(toggle.hidden, true, 'ordinary session occupies no topbar space');
    assert.equal(toggle.nextElementSibling, worktree);
    assert.equal(toggle.type, 'button');
    assert.equal(toggle.getAttribute('aria-controls'), 'worktree-detail team-flow-bar team-acceptance-bar detail-watches');
    assert.equal(toggle.getAttribute('aria-expanded'), 'false');
    assert.equal(glyph.getAttribute('aria-hidden'), 'true');
    assert.equal(action.textContent, '展开详情');

    worktree.hidden = false;
    const branch = add(worktree, 'branch');
    branch.textContent = 'wt tower/session';
    branch.title = 'tower/session · 看板托管';
    const deployment = add(worktree, 'deployment');
    deployment.setAttribute('role', 'alert');
    deployment.textContent = '代码已合回 · 第 36 批主干部署受阻';
    worktree.matchesForTest = {
      '.worktree-badge-branch': branch,
      '.worktree-deploy-handoff [role="alert"],.worktree-deploy-handoff [role="status"]': deployment
    };
    const flow = add(detail, 'team-flow-bar');
    flow.dataset.tone = 'done';
    const headline = add(flow, 'headline');
    headline.textContent = '本轮协同已完成';
    flow.matchesForTest = {
      '.team-flow-headline': headline,
      '.team-flow-meta .team-flow-chip': ['已流转 3 棒', '终验已通过', '共 4k', '17s'].map(textContent => ({textContent}))
    };
    const acceptance = add(detail, 'team-acceptance-bar');
    const count = add(acceptance, 'test-count');
    count.textContent = '2/3 通过';
    acceptance.matchesForTest = {'.team-acceptance-count': count};
    const watches = add(detail, 'detail-watches');
    const watchCard = {
      querySelector(selector) {
        if (selector === 'strong') return {textContent: 'vivo真机复验终态守望'};
        if (selector === '.async-watch-tag[data-tone="watching"]') return {textContent: '守望中'};
        if (selector === '.async-watch-progress') return {textContent: '每 2 分钟检查 · 已查 2 次 · 唤醒 0/6 · 距超时 3h 56m'};
        return null;
      }
    };
    watches.matchesForTest = {'.detail-watch-card': [watchCard]};
    mutate(detail, 'childList');
    assert.equal(toggle.hidden, false);
    assert.equal(shell.classList.contains('wide-info-open'), false);
    assert.equal(checkout.textContent, '部署受阻 · tower/session');
    assert.equal(checkout.dataset.tone, 'failed');
    assert.match(checkout.title, /看板托管.*第 36 批/);
    assert.equal(flowLabel.textContent, '本轮协同已完成 · 已流转 3 棒 · 终验已通过 · 共 4k · 17s');
    headline.textContent = '本轮协同已完成 · 共流转 3 棒';
    mutate(headline, 'characterData');
    assert.equal(flowLabel.textContent, '本轮协同已完成 · 共流转 3 棒 · 终验已通过 · 共 4k · 17s');
    headline.textContent = '本轮报告已送达 · 终验门禁暂不可用';
    flow.matchesForTest['.team-flow-meta .team-flow-chip'] = ['终验暂不可用', '共 4k', '17s'].map(textContent => ({textContent}));
    mutate(headline, 'characterData');
    assert.equal(flowLabel.textContent, '本轮报告已送达 · 终验门禁暂不可用 · 共 4k · 17s');
    headline.textContent = '本轮协同已完成 · 共流转 3 棒';
    flow.matchesForTest['.team-flow-meta .team-flow-chip'] = ['已流转 3 棒', '终验已通过', '共 4k', '17s'].map(textContent => ({textContent}));
    mutate(headline, 'characterData');
    assert.equal(flowLabel.dataset.tone, 'done');
    assert.equal(acceptanceLabel.textContent, '验收清单 · 2/3 通过');
    assert.equal(watchesLabel.hidden, false);
    assert.equal(watchesLabel.textContent, '守望中 · 每 2 分钟检查 · 已查 2 次 · 唤醒 0/6 · 距超时 3h 56m');
    assert.equal(watchesLabel.dataset.tone, 'watching');
    assert.match(watchesLabel.title, /vivo真机复验终态守望/);
    assert.ok([worktree, flow, acceptance, watches].every(item => item.parentElement === detail));

    toggle.click();
    assert.ok(shell.classList.contains('wide-info-open'));
    assert.equal(toggle.getAttribute('aria-expanded'), 'true');
    assert.equal(action.textContent, '收起详情');
    const kept = scope.conversationScroller.kept;

    count.textContent = '3/3 通过';
    deliver([{target: action, type: 'childList'}]);
    assert.equal(acceptanceLabel.textContent, '验收清单 · 2/3 通过');
    mutate(count, 'characterData');
    assert.equal(acceptanceLabel.textContent, '验收清单 · 3/3 通过');
    flow.dataset.tone = 'running';
    headline.textContent = '编排中';
    mutate(flow, 'attributes', 'data-tone');
    assert.match(flowLabel.textContent, /^编排中/);
    assert.equal(flowLabel.dataset.tone, 'running');
    deployment.setAttribute('role', 'status');
    deployment.textContent = '已合回主干 · 正在部署';
    mutate(deployment, 'attributes', 'role');
    assert.equal(checkout.textContent, '部署中 · tower/session');
    assert.equal(toggle.getAttribute('aria-expanded'), 'true');
    assert.equal(scope.conversationScroller.kept, kept);

    toggle.click();
    assert.equal(toggle.getAttribute('aria-expanded'), 'false');
    assert.ok(scope.conversationScroller.kept > kept);
    for (const [key, value] of [['selected', 'session-b'], ['currentComputerEpoch', () => 'computer-b'], ['draft', {id: 'draft-b'}]]) {
      toggle.click();
      scope[key] = value;
      mutate(detailId, 'childList');
      assert.equal(toggle.hidden, false, key);
      assert.equal(toggle.getAttribute('aria-expanded'), 'false', key);
    }
    for (const item of [worktree, flow, acceptance]) item.hidden = true;
    mutate(acceptance, 'attributes', 'hidden');
    assert.equal(toggle.hidden, false, 'standalone async watch keeps disclosure bar visible and collapsed');
    assert.equal(shell.classList.contains('wide-info-open'), false);
    const pausedCard = {
      querySelector(selector) {
        if (selector === 'strong') return {textContent: '次要守望'};
        if (selector === '.async-watch-progress') return {textContent: '已查 1 次'};
        return null;
      }
    };
    watches.matchesForTest = {'.detail-watch-card': [watchCard, pausedCard]};
    mutate(watches, 'childList');
    assert.equal(watchesLabel.textContent, '守望中 1 · 已暂停 1');
    assert.equal(watchesLabel.dataset.tone, 'watching');
    watches.matchesForTest = {'.detail-watch-card': [pausedCard]};
    mutate(watches, 'childList');
    assert.equal(watchesLabel.textContent, '守望已暂停 · 已查 1 次');
    assert.equal(watchesLabel.dataset.tone, 'paused');
    const errorCard = {querySelector(selector) {
      if (selector === 'strong') return {textContent: '异常守望'};
      if (selector === '.async-watch-tag[data-tone="error"]') return {};
      if (selector === '.async-watch-progress') return {textContent: '已查 3 次'};
      return null;
    }};
    watches.matchesForTest = {'.detail-watch-card': [errorCard]};
    mutate(watches, 'childList');
    assert.equal(watchesLabel.textContent, '守望异常 · 已查 3 次');
    assert.equal(watchesLabel.dataset.tone, 'failed');
    watches.matchesForTest = {'.detail-watch-card': [errorCard, watchCard]};
    mutate(watches, 'childList');
    assert.equal(watchesLabel.textContent, '守望异常 1 · 守望中 1');
    assert.equal(watchesLabel.dataset.tone, 'failed');
    watches.hidden = true;
    mutate(watches, 'attributes', 'hidden');
    assert.equal(toggle.hidden, true);
  });

  test('wide worktree summary strips trailing merge timestamp from badge while preserving full tooltip', () => {
    const {nodes, add, worktree, mutate} = fixture({mobile: false, staticWorktree: true});
    const [summary] = nodes.get('detail-info-bar').children;
    const [checkout] = summary.children;
    worktree.hidden = false;
    const branch = add(worktree, 'branch');
    branch.textContent = 'wt tower/demo';
    branch.title = 'tower/demo · 看板托管';
    const merge = add(worktree, 'merge');
    merge.className = 'worktree-auto-merge-result worktree-auto-merge-success';
    merge.textContent = '已合回 tatai-v1 · 今天 11:52';
    worktree.matchesForTest = {
      '.worktree-badge-branch': branch,
      '.worktree-auto-merge-queued,.worktree-auto-merge-result,.worktree-lifecycle-neutral[role="status"],.worktree-repo-lease [role="status"]': merge,
    };
    mutate(worktree, 'attributes', 'hidden');
    assert.equal(checkout.textContent, '已合回 tatai-v1 · tower/demo');
    assert.equal(checkout.dataset.tone, 'done');
    assert.match(checkout.title, /已合回 tatai-v1 · 今天 11:52/);
    merge.textContent = '已合回 tatai-v1，已部署 · 12-25 09:05';
    mutate(merge, 'characterData');
    assert.equal(checkout.textContent, '已合回 tatai-v1，已部署 · tower/demo');
    assert.match(checkout.title, /12-25 09:05/);
  });

  test('independent integration and waiting panels stay visible outside the wide disclosure', () => {
    const {nodes, worktree, mutate} = fixture({mobile: false, staticWorktree: true});
    const toggle = nodes.get('detail-info-bar');
    worktree.hidden = false;
    for (const state of ['integrator', 'waiting']) {
      mutate(worktree, 'attributes', 'hidden');
      assert.equal(toggle.hidden, false);
      toggle.click();
      worktree.dataset[state] = 'true';
      mutate(worktree, 'attributes', 'data-' + state);
      assert.equal(worktree.hidden, false);
      assert.equal(toggle.hidden, true);
      assert.equal(toggle.getAttribute('aria-expanded'), 'false');
      delete worktree.dataset[state];
    }
  });

  test('wide layout claims the released column and hides only the collapsible panels', () => {
    assert.match(page(), /<aside class="sidebar" id="sidebar"/);
    for (const id of ['sidebar-collapse-btn', 'sidebar-expand-btn', 'sidebar-empty-expand-btn']) {
      const markup = new RegExp('<button[^>]*id="' + id + '"[^>]*><svg').exec(page())?.[0];
      assert.ok(markup, id);
      assert.match(markup, /aria-controls="sidebar"/);
    }
    const css = name => readFileSync(resolve(__dirname, '../web/src/styles/' + name + '.css'), 'utf8');
    assert.match(css('base'), /@media\(min-width:761px\)\{\s*#shell\.is-sidebar-collapsed\{grid-template-columns:minmax\(0,1fr\)\}\s*#shell\.is-sidebar-collapsed>\.sidebar\{display:none\}/);
    assert.match(css('detail'), /#shell\.is-sidebar-collapsed :is\(\.conversation-inner,\.composer-inner\)\{max-width:1200px\}/);
    assert.match(css('mobile'), /@media\(max-width:760px\)\{\s*#shell :is\(#sidebar-collapse-btn,#sidebar-expand-btn,#sidebar-empty-expand-btn\)\{display:none\}/);
    const wide = css('ui-polish');
    const ordinary = '#worktree-detail:not([data-integrator="true"]):not([data-waiting="true"])';
    assert.ok(wide.includes(`:not(.wide-info-open) .detail>:is(#detail-watches,#team-flow-bar,#team-acceptance-bar,${ordinary}){display:none}`));
    assert.ok(wide.includes(`.wide-info-open ${ordinary}{max-height:min(45dvh,340px);overflow-y:auto}`));
    assert.doesNotMatch(wide, /wide-chrome-ready[^{}]*#chat-search-bar\{[^}]*display:none/);
    assert.match(wide, /#detail-info-bar\[aria-expanded="true"\] \.mobile-chrome-icon\{transform:rotate\(180deg\)\}/);
  });
}
