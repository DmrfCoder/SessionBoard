'use strict';

const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {resolve} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');
const {legacy} = require('./harness/frontend.cjs');

function fixture({mobile = true, observe = true} = {}) {
  const nodes = new Map();
  const document = {activeElement: null};
  const readyListeners = new Map();
  let mediaListener;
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
      querySelector(selector) { return this.matchesForTest?.[selector] || null; }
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
  const prompt = add(form, 'prompt');
  add(form, 'send');

  const media = {
    matches: mobile,
    addEventListener(name, listener) { assert.equal(name, 'change'); mediaListener = listener; }
  };
  document.createElement = tag => element(tag);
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
    matchMedia: query => { assert.equal(query, '(max-width:760px)'); return media; },
    MutationObserver: observe ? Observer : undefined,
    selected: 'session-a',
    draft: null,
    currentComputerEpoch: () => 'computer-a'
  };
  vm.runInNewContext(legacy('viewport-bindings.js'), scope);
  readyListeners.get('DOMContentLoaded')();
  return {
    scope, document, shell, area, form, prompt, detail, detailId, inner, convo, nodes, add,
    mediaChange(matches) { media.matches = matches; mediaListener(); },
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
  assert.equal(tools.getAttribute('aria-expanded'), 'false');
  assert.match(tools.getAttribute('aria-controls'), /composer-toolbar team-mention-menu/);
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

test('mobile styling uses scoped, higher-specificity fold rules and CSP-compatible controls', () => {
  const css = readFileSync(resolve(__dirname, '../web/src/styles/mobile.css'), 'utf8');
  const script = legacy('viewport-bindings.js');
  assert.doesNotMatch(script, /\bstyle\s*=|\.style\b|\bonclick\s*=|setAttribute\(['"](?:style|on\w+)/i);
  assert.match(css, /^\.mobile-only-ctrl,#mobile-compose-fab,#mobile-aux-toggle\{display:none\}/m);
  assert.match(css, /@media\(max-width:760px\)\{[\s\S]*#shell\.mobile-detail\.mobile-chrome-ready:not\(\.mobile-aux-open\) :is\(#team-flow-bar,#team-acceptance-bar,/);
  assert.match(css, /#shell\.mobile-detail\.mobile-chrome-ready #composer-area:not\(\.mobile-composer-tools-open\) :is\(#team-mention-menu,/);
  assert.match(css, /#composer-area:not\(\.mobile-composer-tools-open\) \.composer-toolbar:has\(\.followup-state\.error,#retry-turn-btn:not\(\[hidden\]\),#reopen-question-btn:not\(\[hidden\]\)\)\{\s+display:flex!important/);
  assert.match(css, /#shell\.mobile-detail\.mobile-composer-collapsed #composer-area \.composer-inner\{display:none\}/);
  assert.match(css, /\.mobile-composer-collapsed .* #mobile-compose-fab\{\s*display:inline-flex/);
});
