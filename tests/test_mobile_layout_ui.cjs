'use strict';

const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {resolve} = require('node:path');
const {test} = require('node:test');
const vm = require('node:vm');
const {legacy, page} = require('./harness/frontend.cjs');

const {fixture} = require('./test_sidebar_collapse_and_topbar_ui.cjs');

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
  const watches = add(detail, 'detail-watches');
  watches.matchesForTest = {'.async-watch-tag[data-tone="watching"]': {}};
  mutate(detail, 'childList');
  assert.match(toggle.getAttribute('aria-controls'), /\bdetail-watches\b/);
  assert.equal(toggle.firstElementChild.textContent, '守望中');
  assert.equal(toggle.dataset.tone, 'watching');

  watches.matchesForTest = {};
  mutate(watches, 'childList');
  assert.equal(toggle.firstElementChild.textContent, '守望已暂停');
  assert.equal(toggle.dataset.tone, 'paused');

  watches.hidden = true;
  mutate(watches, 'attributes', 'hidden');
  const flow = add(detail, 'team-flow-bar');
  flow.dataset.tone = 'running';
  mutate(detail, 'childList');
  assert.equal(toggle.firstElementChild.textContent, '编排中');
  assert.equal(toggle.dataset.tone, 'running');
});

test('the unified wide bar mounts on viewport entry and mobile keeps its own disclosure', () => {
  const {shell, detail, nodes, worktree, mediaChange} = fixture({
    mobile: false, wide: false, staticWorktree: true, detailActions: false
  });
  worktree.hidden = false;
  assert.equal(nodes.has('detail-info-bar'), false);
  mediaChange(true);
  assert.equal(nodes.has('detail-info-bar'), false);
  assert.equal(nodes.has('mobile-aux-toggle'), true);
  mediaChange(false);
  mediaChange(true, 'wide');
  const toggle = nodes.get('detail-info-bar');
  assert.equal(toggle.parentElement, detail);
  assert.equal(toggle.nextElementSibling, worktree);
  assert.equal(toggle.hidden, false);
  toggle.click();
  assert.equal(toggle.getAttribute('aria-expanded'), 'true');

  mediaChange(false, 'wide');
  mediaChange(true);
  assert.equal(toggle.hidden, true);
  assert.equal(toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(shell.classList.contains('wide-info-open'), false);
  nodes.get('mobile-aux-toggle').click();
  assert.equal(shell.classList.contains('mobile-aux-open'), true);
  mediaChange(false);
  mediaChange(true, 'wide');
  assert.equal(nodes.get('detail-info-bar'), toggle);
  assert.equal(toggle.hidden, false);
  assert.equal(toggle.getAttribute('aria-expanded'), 'false');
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
  assert.match(photoButton, /aria-label="从相册选择照片或视频" title="添加照片或视频"><svg width="17" height="17"/);
  assert.doesNotMatch(photoButton, /＋|\s(?:style|onclick)=/i);
  assert.match(css, /#composer-area:not\(\.mobile-composer-tools-open\) \.composer-toolbar:has\(\.followup-state\.error,#retry-turn-btn:not\(\[hidden\]\),#reopen-question-btn:not\(\[hidden\]\)\)\{\s+display:flex!important/);
  assert.match(css, /#shell\.mobile-detail\.mobile-composer-collapsed #composer-area \.composer-inner\{display:none\}/);
  assert.match(css, /\.mobile-composer-collapsed .* #mobile-compose-fab\{\s*display:inline-flex/);
});
