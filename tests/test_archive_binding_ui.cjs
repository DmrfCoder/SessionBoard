'use strict';

const assert = require('node:assert/strict');
const {test} = require('node:test');
const vm = require('node:vm');
const {legacy, page} = require('./harness/frontend.cjs');

const FIRST = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
const SECOND = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
const DOC_URL = 'https://example.com/archive';
const bound = (title = '问题排查', url = DOC_URL) => ({ok: true, bound: true, binding: {title, url}});
const unbound = {ok: true, bound: false, binding: null};
const flush = () => new Promise(resolve => setImmediate(resolve));
const noop = () => {};

function element(tagName = 'div') {
  let text = '';
  const classes = new Set();
  return {
    tagName, hidden: false, dataset: {}, children: [], value: '',
    classList: {
      toggle(name, on) { if (on) classes.add(name); else classes.delete(name); },
      add: name => classes.add(name),
      remove: name => classes.delete(name),
    },
    setAttribute: noop,
    appendChild(node) { this.children.push(node); },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; },
    get textContent() { return text + this.children.map(node => node.textContent).join(''); },
    set textContent(value) { text = String(value); this.children.length = 0; },
    set innerHTML(_) { assert.fail('档案名必须作为文本渲染'); },
  };
}

function fixture() {
  const calls = [];
  const els = new Map();
  const $ = id => {
    if (!els.has(id)) els.set(id, element());
    return els.get(id);
  };
  const chip = $('detail-archive-binding');
  chip.hidden = true;
  delete chip.replaceChildren;
  let clock = 1000;
  let computerId = 'local';
  let guest = false;
  let redraws = 0;
  const sessionRows = [FIRST, SECOND].map(session_id => ({session_id, title: session_id}));
  const response = (data, status = 200) => ({
    ok: status === 200,
    status,
    text: async () => JSON.stringify(data),
  });
  const scope = vm.createContext({readScope: () => '',
    $, URL, AbortController, setTimeout, clearTimeout, boardBase: '', draft: null,
    Date: {now: () => clock},
    isShareGuest: () => guest,
    Tatai: {computers: {activeId: () => computerId}},
    conversation: $('conversation'), messages: $('messages'), list: $('list'),
    createConversationScroller: () => ({reset: noop}),
    createDraftStore: () => ({save: noop, load: () => ''}),
    createMessageCache: () => ({}),
    document: {createElement: element, createTextNode: textContent => ({textContent})},
    isListVisible: () => false, matchMedia: () => ({matches: false}),
    cancelAnimationFrame: noop, listScrollFrame: 0,
    renderList: noop, renderComposer: () => { redraws++; },
    endDraft: () => vm.runInContext('draft=null', scope),
    renderQuestions: noop, localStorage: {getItem: () => null},
    clearPendingPhotos: noop, schedulePromptResize: noop,
    showCachedConversation: noop, refreshQuestions: noop, refreshMessages: noop,
    refreshFollowup: noop, refreshConfirmation: noop, prefetchConversations: noop, showSync: noop,
    hostIcon: () => element('span'), providerName: () => 'ChatGPT',
    taskStatusLabel: () => '已完成', usageText: () => '',
    empty: text => Object.assign(element(), {textContent: text}),
    readScope: () => 'pc:' + computerId + ':',
    computerCacheScope: id => 'pc:' + id + ':',
    connectEvents: noop, schedulePoll: noop, loadModels: noop,
    loadUsageLimits: noop, loadClaudeUsage: noop, loadAntigravityUsage: noop,
    fetch(path, {signal}) {
      if ((path === '/api/sessions' || path.startsWith('/api/sessions?'))) return Promise.resolve(response({sessions: sessionRows}));
      return new Promise((resolve, reject) => {
        calls.push({path, signal, reject, respond: (data, status) => resolve(response(data, status))});
      });
    },
    sessionRows,
  });
  vm.runInContext(legacy('state.js', 'api.js', 'task-view.js', 'navigation.js',
    'refresh.js', 'computer-switch.js', 'draft-composer.js'), scope);
  const run = src => vm.runInContext(src, scope);
  run('tasks=sessionRows; selected=tasks[0].session_id');
  scope.renderDraftComposer = noop;
  scope.refresh = noop;
  return {
    scope, run, calls, chip,
    redraws: () => redraws,
    tick: ms => { clock += ms; },
    setGuest: active => { guest = active; },
    switchTo: id => { computerId = id; },
  };
}

test('archive refresh tolerates missing globals when only the detail and polling scripts load', async () => {
  const scope = vm.createContext({selected: FIRST, URL});
  vm.runInContext(legacy('task-view.js', 'refresh.js'), scope);
  await assert.doesNotReject(() => scope.refreshArchiveBinding());

  const calls = [];
  scope.showTask = undefined;
  scope.fetchBoardJson = (path, {signal}) => new Promise(resolve => {
    calls.push({path, signal, resolve});
  });
  const pending = scope.refreshArchiveBinding();
  const forced = scope.refreshArchiveBinding({force: true});
  assert.deepEqual(calls.map(call => call.path), Array(2).fill('/api/sessions/' + FIRST + '/archive-binding'));
  assert.equal(calls[0].signal.aborted, true);
  assert.equal(calls[1].signal.aborted, false);
  calls[1].resolve(bound('最新档案'));
  await assert.doesNotReject(forced);
  calls[0].resolve(bound('旧档案'));
  await assert.doesNotReject(pending);
  assert.equal(vm.runInContext('archiveBindingBySession.get(selected)?.binding.title', scope), '最新档案');
});

test('showTask renders a stable archive link with a full tooltip and safe new window', async () => {
  const {scope, calls, chip, redraws} = fixture();
  const request = scope.refreshArchiveBinding();
  assert.equal(calls[0].path, '/api/sessions/' + FIRST + '/archive-binding');
  calls[0].respond(bound());
  await request;
  const [link] = chip.children;
  assert.equal(chip.hidden, false);
  assert.equal(link.tagName, 'a');
  assert.equal(link.className, 'detail-archive-binding-link');
  assert.equal(link.title, '问题档案：问题排查（点击打开）');
  assert.equal(link.href, DOC_URL);
  assert.equal(link.target, '_blank');
  assert.equal(link.rel, 'noopener noreferrer');
  assert.equal(link.children[0].textContent, '问题档案 ·');
  assert.equal(link.children[1].textContent, '问题排查');
  assert.equal(redraws(), 1);
  scope.showTask();
  assert.equal(chip.children[0], link);
});

test('absent or unsafe URLs render plain text and never interpret markup in a title', async () => {
  const {scope, calls, chip} = fixture();
  const title = '<b>未解析的标签</b>';
  for (const [index, url] of [null, 'javascript:void(0)', '//example.com/archive', 'https://', 'https:///example.com'].entries()) {
    const request = scope.refreshArchiveBinding({force: true});
    calls[index].respond(bound(title, url));
    await request;
    const [span] = chip.children;
    assert.equal(span.tagName, 'span');
    assert.equal(span.className, 'detail-archive-binding-chip');
    assert.equal(span.title, '问题档案：' + title);
    assert.equal(span.href, undefined);
    assert.equal(span.children[1].textContent, title);
    assert.deepEqual(span.children[1].children, []);
  }
  assert.equal(scope.safeArchiveBindingUrl('http://example.com/archive'), 'http://example.com/archive');
});

test('unbound, 404 and network failure hide a previously displayed binding', async () => {
  for (const fail of [
    call => call.respond(unbound),
    call => call.respond({error: 'task not observed'}, 404),
    call => call.reject(new Error('network unavailable')),
  ]) {
    const {scope, calls, chip, redraws} = fixture();
    const first = scope.refreshArchiveBinding();
    calls[0].respond(bound());
    await first;
    const next = scope.refreshArchiveBinding({force: true});
    fail(calls[1]);
    await next;
    assert.equal(chip.hidden, true);
    assert.equal(chip.textContent, '');
    assert.equal(chip.dataset.sig, undefined);
    assert.equal(redraws(), 2);
    await scope.refreshArchiveBinding();
    assert.equal(calls.length, 2);
  }
});

test('select aborts the old request and forces a fresh query without mixing sessions', async () => {
  const {scope, calls, chip} = fixture();
  scope.select(FIRST);
  scope.select(SECOND);
  assert.equal(calls[0].signal.aborted, true);
  assert.equal(calls[1].path, '/api/sessions/' + SECOND + '/archive-binding');
  calls[1].respond(bound('当前会话'));
  await flush();
  calls[0].respond(bound('旧会话'));
  await flush();
  assert.match(chip.textContent, /当前会话$/);
  assert.doesNotMatch(chip.textContent, /旧会话/);
  scope.select(SECOND);
  assert.equal(calls.length, 3);
  calls[2].respond(bound('当前会话'));
  await flush();
});

test('drafts, absent selection, share guests and synthetic sessions hide bindings without fetching', async () => {
  const {scope, run, calls, chip, setGuest} = fixture();
  const request = scope.refreshArchiveBinding();
  calls[0].respond(bound());
  await request;

  setGuest(true);
  scope.select(FIRST);
  assert.equal(chip.hidden, true);
  await scope.refreshArchiveBinding({force: true});
  setGuest(false);
  scope.showTask();
  assert.equal(chip.hidden, false);
  run("selected=null; draft={name:'测试',host:'codex'}");
  scope.renderDraft();
  assert.equal(chip.hidden, true);
  await scope.refreshArchiveBinding({force: true});

  for (const setup of [
    'draft=null; selected=null',
    "selected='not-a-uuid'",
    'selected=tasks[0].session_id; tasks[0].is_draft_creating=true',
    'tasks[0].is_draft_creating=false; tasks[0].is_repo_integrator=true',
  ]) {
    run(setup);
    scope.showTask();
    await scope.refreshArchiveBinding({force: true});
    assert.equal(chip.hidden, true);
    assert.equal(chip.textContent, '');
  }
  assert.equal(calls.length, 1);
});

test('polling respects both TTLs and refreshes only changed binding content', async () => {
  const {scope, calls, chip, tick, redraws} = fixture();
  await scope.refreshOnce();
  assert.equal(calls.length, 1);
  calls[0].respond(unbound);
  await flush();
  assert.equal(chip.hidden, true);
  assert.equal(redraws(), 1); // The list refresh renders once; the unbound response adds no render.
  tick(29999);
  await scope.refreshArchiveBinding();
  assert.equal(calls.length, 1);
  tick(1);
  const firstBinding = scope.refreshArchiveBinding();
  await scope.refreshArchiveBinding();
  assert.equal(calls.length, 2);
  calls[1].respond(bound());
  await firstBinding;
  const [link] = chip.children;
  tick(59999);
  await scope.refreshArchiveBinding();
  assert.equal(calls.length, 2);
  tick(1);
  const same = scope.refreshArchiveBinding();
  calls[2].respond(bound());
  await same;
  assert.equal(redraws(), 2);
  assert.equal(chip.children[0], link);
  const changed = scope.refreshArchiveBinding({force: true});
  calls[3].respond(bound('问题排查', 'https://example.com/updated'));
  await changed;
  assert.equal(redraws(), 3);
  assert.equal(chip.children[0].href, 'https://example.com/updated');
});

test('computer switch clears bindings and aborts a pending request', async () => {
  const {scope, run, calls, chip, switchTo} = fixture();
  const request = scope.refreshArchiveBinding();
  calls[0].respond(bound());
  await request;
  const pending = scope.refreshArchiveBinding({force: true});
  switchTo('remote');
  scope.showTask();
  assert.equal(chip.hidden, true);
  scope.handleComputerSwitched({prevId: 'local', id: 'remote'});
  assert.equal(calls[1].signal.aborted, true);
  calls[1].respond(bound('旧电脑'));
  await pending;
  assert.equal(run('archiveBindingBySession.size'), 0);
  assert.equal(chip.hidden, true);
});

test('mobile rules preserve a 40px unbound header and show only the archive row when eligible', () => {
  const html = page();
  assert.match(html, /id="detail-status"><\/span><span class="detail-archive-binding" id="detail-archive-binding" hidden><\/span><span class="detail-dispatch-source" id="detail-dispatch-source" hidden><\/span><span id="detail-usage">/);
  assert.match(html, /\.detail-archive-binding:not\(\[hidden\]\)\{display:inline-flex\}/);
  assert.match(html, /\.detail-archive-binding-name\{[^}]*max-width:260px[^}]*text-overflow:ellipsis/);
  const mobile = html.slice(html.indexOf('@media(max-width:760px){'));
  const eligible = '#shell.mobile-detail.mobile-chrome-ready:not(.keyboard-open):not(.mobile-header-collapsed) #detail-head:not(.is-editing-title)';
  const visible = ':is(#detail-archive-binding,#detail-dispatch-source):not([hidden])';
  assert.ok(mobile.includes('#shell.mobile-detail.mobile-chrome-ready #detail-head:not(.is-editing-title){\n    height:40px;min-height:40px'));
  assert.ok(mobile.includes(eligible + ':has(' + visible + '){\n    height:auto;min-height:56px'));
  assert.ok(mobile.includes(eligible + ' .detail-meta:has(> ' + visible + '){display:flex}'));
  assert.ok(mobile.includes('.detail-meta:has(> #detail-archive-binding) > :not(#detail-archive-binding):not(#detail-dispatch-source){display:none}'));
  assert.ok(mobile.includes('#detail-archive-binding .detail-archive-binding-name{max-width:100%}'));
});

test('a structured binding opens the installed extension from the badge and menu', async () => {
  const f = fixture();
  const opened = [];
  f.scope.Tatai.extensionPanels = {
    hasPanel: id => id === 'extension-one',
    open: (id, {itemId}) => opened.push([id, itemId]),
  };
  const request = f.scope.refreshArchiveBinding();
  f.calls[0].respond({ok: true, bound: true, binding: {title: '已绑定', url: DOC_URL,
    panel_id: 'extension-one', item_id: 'item-42'}});
  await request;
  assert.equal(f.chip.children[0].tagName, 'button');
  f.chip.children[0].onclick();
  f.run("$('detail-archive-open').onclick()");
  assert.deepEqual(opened, [['extension-one', 'item-42'], ['extension-one', 'item-42']]);
  f.scope.Tatai.extensionPanels.hasPanel = () => false;
  f.run('renderDetailArchiveBinding(archiveBindingBySession.get(archiveBindingKey(selected)).binding)');
  assert.equal(f.chip.children[0].tagName, 'a');
  f.setGuest(true);
  f.run('renderDetailArchiveBinding(archiveBindingBySession.get(selected)?.binding)');
  assert.equal(f.chip.hidden, true);
  assert.equal(f.run("$('detail-archive-open').hidden"), true);
});
