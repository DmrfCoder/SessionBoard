'use strict';

const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {resolve} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');
const {legacy, page} = require('./harness/frontend.cjs');

function fixture({mobile = true, wide = !mobile, observe = true, detailActions = true} = {}) {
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
  const detail = add(shell, 'detail');
  const head = add(detail, 'detail-head');
  const detailId = add(head, 'detail-id');
  if (detailActions) {
    const actions = add(head, 'detail-actions');
    head.matchesForTest = {'.detail-actions': actions};
    add(actions, 'share-session-btn');
  }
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
    scope, document, shell, area, form, prompt, detail, detailId, inner, convo, nodes, add,
    mediaChange(matches, mode = 'mobile') {
      const query = media.get(queries[mode]);
      query.matches = matches;
      query.listener();
    },
    deliver(records) { mutationObserver.callback(records); },
    mutate(target, type, attributeName) {
      assert.ok([...mutationObserver.targets].some(([node, options]) => {
        return (node === target || (options.subtree && node.contains(target))) &&
          options[type] && (!attributeName || options.attributeFilter.includes(attributeName));
      }), 'the changed node is observed for this mutation');
      mutationObserver.callback([{target, type, attributeName}]);
    }
  };
}

test('top disclosures default to compact, report active flow and checklist, and restore focus', () => {
  const env = fixture();
  const {shell, area, detail, nodes, add, mutate, document} = env;
  const toggle = nodes.get('mobile-aux-toggle');
  assert.equal(toggle.parentElement.id, 'detail-head');
  assert.equal(toggle.firstElementChild.textContent, '信息');
  assert.equal(toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(shell.classList.contains('mobile-aux-open'), false);
  assert.equal(area.classList.contains('mobile-composer-tools-open'), false);

  const flow = add(detail, 'team-flow-bar');
  const acceptance = add(detail, 'team-acceptance-bar');
  flow.dataset.tone = 'running';
  acceptance.matchesForTest = {'.team-acceptance-count.is-pass': {textContent: '0/1 通过'}};
  mutate(detail, 'childList');
  assert.equal(toggle.firstElementChild.textContent, '编排中 · 验收 0/1');
  assert.equal(toggle.dataset.tone, 'running');

  toggle.click();
  assert.equal(shell.classList.contains('mobile-aux-open'), true);
  assert.equal(toggle.getAttribute('aria-expanded'), 'true');
  toggle.click();
  assert.equal(shell.classList.contains('mobile-aux-open'), false);

  flow.dataset.tone = 'failed';
  flow.matchesForTest = {'.gate-fuse_warning': {}};
  mutate(flow, 'attributes', 'data-tone');
  acceptance.matchesForTest['.team-acceptance-count.is-pass'].textContent = '1/1 通过';
  mutate(acceptance, 'childList');
  assert.equal(toggle.firstElementChild.textContent, '熔断 · 验收 1/1');
  assert.equal(toggle.dataset.tone, 'failed');

  nodes.get('mobile-header-collapse').click();
  assert.equal(shell.classList.contains('mobile-header-collapsed'), true);
  const restore = nodes.get('mobile-header-restore');
  assert.equal(document.activeElement, restore);
  assert.equal(restore.firstElementChild.textContent, '熔断 · 验收 1/1');
  assert.equal(restore.getAttribute('aria-expanded'), 'false');
  restore.click();
  assert.equal(shell.classList.contains('mobile-header-collapsed'), false);
  assert.equal(document.activeElement, toggle);
});

test('composer tools and reading mode disclose independently and show queued count', () => {
  const {shell, area, form, prompt, nodes, mutate, document} = fixture();
  const tools = nodes.get('mobile-composer-tools-toggle');
  const fab = nodes.get('mobile-compose-fab');
  const hide = nodes.get('mobile-composer-collapse');
  assert.equal(tools.parentElement, form);
  assert.equal(hide.parentElement, form);
  assert.equal(tools.getAttribute('aria-expanded'), 'false');
  assert.match(tools.getAttribute('aria-controls'), /composer-toolbar team-mention-menu/);
  assert.doesNotMatch(tools.getAttribute('aria-controls'), /\bphoto-picker\b/);
  const glyph = tools.children[1];
  assert.equal(glyph.getAttribute('aria-hidden'), 'true');
  assert.equal(glyph.firstElementChild.tag, 'svg');
  assert.equal(glyph.firstElementChild.firstElementChild.tag, 'path');
  tools.click();
  assert.equal(area.classList.contains('mobile-composer-tools-open'), true);
  assert.equal(tools.getAttribute('aria-expanded'), 'true');
  tools.click();
  assert.equal(area.classList.contains('mobile-composer-tools-open'), false);

  nodes.get('queued-panel').hidden = false;
  nodes.get('queued-count').textContent = '2';
  mutate(nodes.get('queued-count'), 'childList');
  assert.equal(tools.firstElementChild.textContent, '排队 2');
  hide.click();
  assert.equal(shell.classList.contains('mobile-composer-collapsed'), true);
  assert.equal(fab.getAttribute('aria-expanded'), 'false');
  assert.equal(fab.firstElementChild.textContent, '回复 · 排队 2');
  assert.equal(document.activeElement, fab);
  fab.click();
  assert.equal(shell.classList.contains('mobile-composer-collapsed'), false);
  assert.equal(fab.getAttribute('aria-expanded'), 'true');
  assert.equal(document.activeElement, prompt);

  hide.click();
  shell.classList.add('keyboard-open');
  mutate(shell, 'attributes', 'class');
  assert.equal(shell.classList.contains('mobile-composer-collapsed'), false);
});

test('one photo button click opens the native input with tools closed, open, or typing', () => {
  const {scope, document, shell, area, nodes, prompt} = fixture();
  vm.runInNewContext(legacy('composer-bindings.js'), scope);
  const picker = nodes.get('photo-picker');
  let opens = 0;
  nodes.get('photo-input').addEventListener('click', () => { opens += 1; });

  picker.click();
  assert.equal(opens, 1);
  assert.equal(area.classList.contains('mobile-composer-tools-open'), false);
  nodes.get('mobile-composer-tools-toggle').click();
  picker.click();
  assert.equal(opens, 2);
  assert.equal(area.classList.contains('mobile-composer-tools-open'), true);
  nodes.get('mobile-composer-tools-toggle').click();

  prompt.focus();
  shell.classList.add('keyboard-open');
  let prevented = false;
  picker.fire('mousedown', {preventDefault() { prevented = true; }});
  assert.equal(prevented, true, 'keep the typing layout in place through the click');
  picker.click();
  assert.equal(opens, 3);
  assert.equal(document.activeElement, prompt);
  assert.equal(area.classList.contains('mobile-composer-tools-open'), false);
});

test('approval, ruling, retry, reopened question, and error states keep actions accessible', () => {
  const {shell, nodes, inner, add, mutate} = fixture();
  const hide = nodes.get('mobile-composer-collapse');
  const tools = nodes.get('mobile-composer-tools-toggle');
  const ruling = add(inner, 'team-gate-ruling-bar', true);
  const followup = nodes.get('followup-state');
  for (const [id, node] of [
    ['approval', nodes.get('approval')],
    ['confirmation-review', nodes.get('confirmation-review')],
    ['question-panel', nodes.get('question-panel')],
    ['reopen-question-btn', nodes.get('reopen-question-btn')],
    ['retry-turn-btn', nodes.get('retry-turn-btn')],
    ['team-gate-ruling-bar', ruling]
  ]) {
    hide.click();
    assert.equal(shell.classList.contains('mobile-composer-collapsed'), true, id);
    node.hidden = false;
    mutate(node, 'attributes', 'hidden');
    assert.equal(shell.classList.contains('mobile-composer-collapsed'), false, id);
    assert.equal(hide.disabled, true, id);
    if (node === ruling) assert.equal(tools.firstElementChild.textContent, '待裁决');
    node.hidden = true;
    mutate(node, 'attributes', 'hidden');
    assert.equal(hide.disabled, false, id);
  }
  hide.click();
  followup.classList.add('error');
  mutate(followup, 'attributes', 'class');
  assert.equal(shell.classList.contains('mobile-composer-collapsed'), false);
  assert.equal(tools.firstElementChild.textContent, '请检查');
});

test('session changes reset disclosures while rerenders preserve state', () => {
  const {scope, nodes, shell, area, detailId, mutate} = fixture();
  const aux = nodes.get('mobile-aux-toggle');
  const tools = nodes.get('mobile-composer-tools-toggle');
  aux.click();
  tools.click();
  mutate(detailId, 'childList');
  assert.equal(shell.classList.contains('mobile-aux-open'), true);
  assert.equal(area.classList.contains('mobile-composer-tools-open'), true);

  scope.selected = 'session-b';
  mutate(detailId, 'childList');
  assert.equal(shell.classList.contains('mobile-aux-open'), false);
  assert.equal(area.classList.contains('mobile-composer-tools-open'), false);
  nodes.get('mobile-header-collapse').click();
  nodes.get('mobile-composer-collapse').click();
  scope.currentComputerEpoch = () => 'computer-b';
  mutate(detailId, 'childList');
  assert.equal(shell.classList.contains('mobile-header-collapsed'), false);
  assert.equal(shell.classList.contains('mobile-composer-collapsed'), false);
});

test('desktop defers mounting until a mobile viewport, including when MutationObserver is unavailable', () => {
  const {shell, nodes, mediaChange} = fixture({mobile: false, observe: false});
  assert.equal(nodes.has('mobile-aux-toggle'), false);
  mediaChange(true);
  assert.equal(nodes.has('mobile-aux-toggle'), true);
  assert.equal(shell.classList.contains('mobile-chrome-ready'), true);
  nodes.get('mobile-aux-toggle').click();
  assert.equal(shell.classList.contains('mobile-aux-open'), true);
});

test('mobile worktree detail folds into top disclosure except integrator and waiting views', () => {
  const {detail, nodes, add, mutate} = fixture();
  const toggle = nodes.get('mobile-aux-toggle');
  assert.match(toggle.getAttribute('aria-controls'), /\bworktree-detail\b/);

  const worktree = add(detail, 'worktree-detail');
  mutate(detail, 'childList');
  assert.equal(toggle.firstElementChild.textContent, '隔离');
  assert.equal(toggle.dataset.tone, '');

  worktree.matchesForTest = {'.worktree-auto-merge-blocked,.worktree-danger': {}};
  mutate(worktree, 'childList');
  assert.equal(toggle.firstElementChild.textContent, '隔离受阻');
  assert.equal(toggle.dataset.tone, 'paused');

  worktree.dataset.integrator = 'true';
  mutate(worktree, 'attributes', 'data-integrator');
  assert.equal(toggle.firstElementChild.textContent, '信息');
  assert.equal(toggle.dataset.tone, '');

  delete worktree.dataset.integrator;
  worktree.dataset.waiting = 'true';
  mutate(worktree, 'attributes', 'data-waiting');
  assert.equal(toggle.firstElementChild.textContent, '信息');

  delete worktree.dataset.waiting;
  const flow = add(detail, 'team-flow-bar');
  flow.dataset.tone = 'running';
  mutate(detail, 'childList');
  assert.equal(toggle.firstElementChild.textContent, '编排中');
  assert.equal(toggle.dataset.tone, 'running');
});

test('wide viewport (desktop and tablet) worktree defaults closed and opens from the first detail action', () => {
  const {shell, detail, nodes, add, mutate, deliver} = fixture({mobile: false, wide: true});
  const toggle = nodes.get('worktree-detail-toggle');
  assert.equal(nodes.has('mobile-aux-toggle'), false);
  assert.equal(shell.classList.contains('wide-chrome-ready'), true);
  assert.equal(nodes.get('detail-actions').firstElementChild, toggle);
  assert.equal(toggle.type, 'button');
  assert.equal(toggle.classList.contains('pill-toggle'), true);
  assert.equal(toggle.classList.contains('wide-only-ctrl'), true);
  assert.equal(toggle.getAttribute('aria-controls'), 'worktree-detail');
  assert.equal(toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(toggle.title, '展开 Git Worktree 状态与操作');
  assert.equal(toggle.firstElementChild.classList.contains('mobile-chrome-label'), true);
  const icon = toggle.children[1];
  assert.equal(icon.classList.contains('mobile-chrome-icon'), true);
  assert.equal(icon.getAttribute('aria-hidden'), 'true');
  assert.equal(icon.textContent, '⌄');
  assert.equal(toggle.hidden, true);

  const worktree = add(detail, 'worktree-detail');
  mutate(detail, 'childList');
  assert.equal(toggle.hidden, false);
  assert.equal(toggle.firstElementChild.textContent, '隔离');
  assert.equal(toggle.dataset.tone, '');
  assert.equal(shell.classList.contains('wide-worktree-open'), false);

  toggle.click();
  assert.equal(shell.classList.contains('wide-worktree-open'), true);
  assert.equal(toggle.getAttribute('aria-expanded'), 'true');
  assert.equal(toggle.title, '收起 Git Worktree 状态与操作');
  const status = add(worktree, 'worktree-status');
  worktree.matchesForTest = {'.worktree-auto-merge-blocked,.worktree-danger': status};
  deliver([{target: toggle.firstElementChild, type: 'childList'}]);
  assert.equal(toggle.firstElementChild.textContent, '隔离', 'ignore disclosure updates from the observer');
  mutate(worktree, 'childList');
  assert.equal(toggle.firstElementChild.textContent, '隔离受阻');
  assert.equal(toggle.dataset.tone, 'paused');
  assert.equal(toggle.getAttribute('aria-expanded'), 'true', 'same-session refresh preserves expansion');

  delete worktree.matchesForTest;
  mutate(status, 'attributes', 'class');
  assert.equal(toggle.firstElementChild.textContent, '隔离');
  assert.equal(toggle.dataset.tone, '');
  toggle.click();
  assert.equal(shell.classList.contains('wide-worktree-open'), false);
  assert.equal(toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(toggle.title, '展开 Git Worktree 状态与操作');
});

test('wide worktree closes when the session, computer, or draft changes', () => {
  const {scope, shell, detail, detailId, nodes, add, mutate} = fixture({mobile: false, wide: true});
  add(detail, 'worktree-detail');
  mutate(detail, 'childList');
  const toggle = nodes.get('worktree-detail-toggle');
  for (const [key, value] of [
    ['selected', 'session-b'],
    ['currentComputerEpoch', () => 'computer-b'],
    ['draft', {id: 'draft-b'}]
  ]) {
    toggle.click();
    assert.equal(toggle.getAttribute('aria-expanded'), 'true', key);
    scope[key] = value;
    mutate(detailId, 'childList');
    assert.equal(toggle.hidden, false, key);
    assert.equal(toggle.getAttribute('aria-expanded'), 'false', key);
    assert.equal(shell.classList.contains('wide-worktree-open'), false, key);
  }
});

test('wide viewport hides the toggle and closes it for integrator, waiting, and hidden worktree detail', () => {
  const {shell, detail, nodes, add, mutate} = fixture({mobile: false, wide: true});
  const worktree = add(detail, 'worktree-detail');
  mutate(detail, 'childList');
  const toggle = nodes.get('worktree-detail-toggle');
  for (const view of ['integrator', 'waiting']) {
    toggle.click();
    worktree.dataset[view] = 'true';
    mutate(worktree, 'attributes', 'data-' + view);
    assert.equal(toggle.hidden, true, view);
    assert.equal(toggle.getAttribute('aria-expanded'), 'false', view);
    assert.equal(shell.classList.contains('wide-worktree-open'), false, view);
    delete worktree.dataset[view];
    mutate(worktree, 'attributes', 'data-' + view);
    assert.equal(toggle.hidden, false, view);
    assert.equal(toggle.getAttribute('aria-expanded'), 'false', view);
  }
  toggle.click();
  worktree.hidden = true;
  mutate(worktree, 'attributes', 'hidden');
  assert.equal(toggle.hidden, true);
  assert.equal(toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(shell.classList.contains('wide-worktree-open'), false);
});

test('wide toggle mounts on viewport entry, falls back to the header, and closes on exit', () => {
  const {shell, detail, nodes, add, mediaChange} = fixture({mobile: false, wide: false, detailActions: false});
  add(detail, 'worktree-detail');
  assert.equal(nodes.has('worktree-detail-toggle'), false);
  assert.equal(shell.classList.contains('wide-chrome-ready'), false);

  mediaChange(true);
  assert.equal(nodes.has('worktree-detail-toggle'), false);
  assert.equal(nodes.has('mobile-aux-toggle'), true);
  mediaChange(false);
  mediaChange(true, 'wide');
  const toggle = nodes.get('worktree-detail-toggle');
  assert.equal(nodes.get('detail-head').firstElementChild, toggle);
  assert.equal(toggle.hidden, false);
  toggle.click();
  assert.equal(toggle.getAttribute('aria-expanded'), 'true');

  mediaChange(false, 'wide');
  assert.equal(toggle.hidden, true);
  assert.equal(toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(shell.classList.contains('wide-worktree-open'), false);
  mediaChange(true, 'wide');
  assert.equal(nodes.get('worktree-detail-toggle'), toggle);
  assert.equal(toggle.hidden, false);
  assert.equal(toggle.getAttribute('aria-expanded'), 'false');
});

test('wide CSS folds ordinary worktree detail across desktop and tablet while preserving touch tap targets', () => {
  const css = readFileSync(resolve(__dirname, '../web/src/styles/mobile.css'), 'utf8');
  const wideMedia = /@media\s*\(min-width:761px\)\{([\s\S]*?)\n\}/.exec(css)?.[1];
  const touchMedia = /@media\s*\(min-width:761px\) and \(any-pointer:coarse\),\s*\(min-width:761px\) and \(hover:none\)\{([\s\S]*?)\n\}/.exec(css)?.[1];
  assert.match(css, /^\.wide-only-ctrl\{display:none\}/m);
  assert.ok(wideMedia);
  assert.match(wideMedia, /#shell\.wide-chrome-ready \.wide-only-ctrl:not\(\[hidden\]\)\{display:inline-flex;align-items:center;gap:4px\}/);
  assert.match(wideMedia, /#shell\.wide-chrome-ready #detail-head\.is-editing-title #worktree-detail-toggle\{display:none\}/);
  assert.match(wideMedia, /#worktree-detail-toggle\[data-tone="paused"\]::before\{[^}]*border-radius:50%;background:/);
  assert.match(wideMedia, /#worktree-detail-toggle\[aria-expanded="true"\]\{[^}]*background:[^}]*border-color:/);
  assert.match(wideMedia, /#worktree-detail-toggle\[aria-expanded="true"\] \.mobile-chrome-icon\{transform:rotate\(180deg\)\}/);
  const ordinary = '#worktree-detail:not([data-integrator="true"]):not([data-waiting="true"])';
  assert.ok(wideMedia.includes(`#shell.wide-chrome-ready:not(.wide-worktree-open) ${ordinary}{display:none}`));
  assert.ok(wideMedia.includes(`#shell.wide-chrome-ready.wide-worktree-open ${ordinary}{max-height:min(45dvh,340px);overflow-y:auto}`));
  assert.ok(touchMedia);
  assert.match(touchMedia, /#shell\.wide-chrome-ready #worktree-detail-toggle\{min-height:40px\}/);
});

test('mobile styling uses scoped, higher-specificity fold rules and CSP-compatible controls', () => {
  const css = readFileSync(resolve(__dirname, '../web/src/styles/mobile.css'), 'utf8');
  const script = legacy('viewport-bindings.js');
  assert.doesNotMatch(script, /\bstyle\s*=|\.style\b|\bonclick\s*=|setAttribute\(['"](?:style|on\w+)/i);
  assert.match(css, /^\.mobile-only-ctrl,#mobile-compose-fab,#mobile-aux-toggle\{display:none\}/m);
  assert.match(css, /@media\(max-width:760px\)\{[\s\S]*#shell\.mobile-detail\.mobile-chrome-ready:not\(\.mobile-aux-open\) :is\(#team-flow-bar,#team-acceptance-bar,#worktree-detail:not\(\[data-integrator="true"\]\):not\(\[data-waiting="true"\]\),/);
  assert.match(css, /#shell\.mobile-detail\.mobile-chrome-ready\.mobile-aux-open #worktree-detail:not\(\[data-integrator="true"\]\):not\(\[data-waiting="true"\]\)\{\s*max-height:min\(45dvh,340px\);overflow-y:auto/);
  assert.match(css, /#shell\.mobile-detail\.mobile-chrome-ready\.mobile-aux-open \.detail-actions\{order:1;flex:1 0 100%;flex-wrap:wrap\}/);
  assert.match(css, /#shell\.mobile-detail\.mobile-chrome-ready\.mobile-aux-open #detail-context-usage\{order:2;max-width:100%;overflow:hidden;text-overflow:ellipsis\}/);
  assert.match(css, /#shell\.mobile-detail\.mobile-chrome-ready #composer-area:not\(\.mobile-composer-tools-open\) :is\(#team-mention-menu,/);
  for (const [, selector, declarations] of css.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    if (/#photo-picker|\.photo-picker|\.compose-bar-left/.test(selector)) {
      assert.doesNotMatch(declarations, /display:\s*none/, selector);
    }
  }
  assert.match(css, /\.mobile-chrome-ready #compose-bar,\.mobile-chrome-ready \.compose-bar-left,[\s\S]*?\{display:contents\}/);
  assert.match(css, /#form\{\s*display:grid;grid-template-columns:auto auto minmax\(0,1fr\) auto auto/);
  assert.match(css, /\.keyboard-open #composer-area:not\(\.mobile-composer-tools-open\) #form\{\s*grid-template-columns:auto minmax\(0,1fr\) auto/);
  const photoButton = /<button\b[^>]*\bid="photo-picker"[^>]*>[\s\S]*?<\/button>/.exec(page())?.[0];
  assert.match(photoButton, /aria-label="从相册选择图片" title="添加图片"><svg width="17" height="17"/);
  assert.doesNotMatch(photoButton, /＋|\s(?:style|onclick)=/i);
  assert.match(css, /#composer-area:not\(\.mobile-composer-tools-open\) \.composer-toolbar:has\(\.followup-state\.error,#retry-turn-btn:not\(\[hidden\]\),#reopen-question-btn:not\(\[hidden\]\)\)\{\s+display:flex!important/);
  assert.match(css, /#shell\.mobile-detail\.mobile-composer-collapsed #composer-area \.composer-inner\{display:none\}/);
  assert.match(css, /\.mobile-composer-collapsed .* #mobile-compose-fab\{\s*display:inline-flex/);
});
