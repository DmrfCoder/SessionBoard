'use strict';

const assert = require('node:assert/strict');
const {test} = require('node:test');
const flush = () => new Promise(resolve => setImmediate(resolve));
const ROOT = '/api/extensions/panels';

function node(tag) {
  const el = Object.assign(new EventTarget(), {
    tag, hidden: false, children: [], attributes: {}, textContent: '',
    setAttribute(key, value) { this.attributes[key] = value; },
    append(...children) { for (const child of children) { this.children.push(child); child.parent = this; } },
    replaceChildren(...children) { this.children = []; this.append(...children); },
    remove() { if (this.parent) this.parent.children = this.parent.children.filter(child => child !== this); },
    showModal() { this.open = true; },
    close() { this.open = false; },
    click() { this.dispatchEvent(new Event('click')); },
  });
  if (tag === 'iframe') {
    el.messages = [];
    el.contentWindow = {postMessage: message => el.messages.push(message)};
  }
  return el;
}

function find(parent, tag) {
  if (parent.tag === tag) return parent;
  for (const child of parent.children ?? []) {
    const match = find(child, tag);
    if (match) return match;
  }
}

async function fixture(t, {guest = false, base = '/tower', sandbox, status = 200} = {}) {
  const {createExtensionPanels} = await import('../web/src/extension-panels/index.js');
  const body = node('body');
  const docs = Object.assign(new EventTarget(), {
    body, createElement: node, createElementNS: (_, tag) => node(tag),
    createTextNode: textContent => ({textContent}),
    getElementById: () => null,
    querySelector: () => sandbox ? {content: sandbox} : null,
  });
  let seq = 0, themeListener, onSwitch;
  const calls = [], urls = [], copies = [], stripped = [];
  const win = Object.assign(new EventTarget(), {
    Event, setTimeout, clearTimeout, open: (...args) => urls.push(args),
    crypto: {randomUUID: () => 'test-channel-' + ++seq},
    DOMParser: class {
      parseFromString() {
        const head = [];
        const unwanted = (localName, value) => ({localName, getAttribute: () => value,
          remove: () => stripped.push(localName)});
        return {
          createElement: tag => ({tag}),
          querySelectorAll: () => [unwanted('base'), unwanted('meta', 'ReFrEsH')],
          head: {prepend: (...nodes) => head.push(...nodes)},
          documentElement: {get outerHTML() {
            return head.map(x => x.content || x.textContent || '').join('\n');
          }},
        };
      }
    },
  });
  const list = [{id: 'one', title: 'First', icon: 'archive'}];
  const response = (data, code = 200) => ({ok: code === 200, status: code, json: async () => data});
  const state = {status, list, async rpc() { return response({ok: false, status: 422, data: {reason: 3}, error: 'Upstream refused'}); }};
  const net = {async request(path, init) {
    calls.push({path, init});
    if (path === ROOT) return response({ok: true, panels: state.list}, state.status);
    if (path.endsWith('/page')) return response({ok: true, title: 'First page', html: '<html></html>'}, state.pageStatus);
    return state.rpc(init);
  }};
  const button = node('button');
  const ui = createExtensionPanels({net, document: docs, window: win, isGuest: () => guest, basePath: base,
    themes: {current: () => 'classic', subscribe: fn => { themeListener = fn; }},
    copyText: async value => { copies.push(value); return true; }});
  t.after(() => ui.destroy());
  await ui.bindBoard({button, computers: {subscribeSwitch(fn) { onSwitch = fn; return () => { onSwitch = null; }; }}});
  const frame = () => find(body, 'iframe');
  function message(value, options = {}) {
    const frameNode = options.frame ?? frame();
    const event = new Event('message');
    Object.assign(event, {origin: options.origin ?? 'null', source: options.source ?? frameNode.contentWindow,
      data: {channelId: frameNode.src.split('#')[1], ...value}});
    win.dispatchEvent(event);
  }
  async function load() {
    button.click();
    await flush();
    const iframe = frame();
    message({type: 'tower-visual-ready', id: iframe.src.split('#')[1]});
    message({type: 'tower-ext-ready'});
    return iframe;
  }
  return {ui, button, body, state, calls, urls, copies, stripped, frame, message, load, theme: x => themeListener(x), switchTo: () => onSwitch()};
}

test('discovers panels, hides unsupported routes, and never queries as a guest', async t => {
  const f = await fixture(t);
  assert.equal(f.button.hidden, false);
  assert.equal(f.button.title, 'First');
  assert.equal(f.button.attributes['aria-label'], 'First');
  f.state.list = [...f.state.list, {id: 'two', title: 'Second'}];
  await f.ui.refresh();
  assert.equal(f.button.title, '扩展面板');
  for (const status of [404, 405, 501, 403]) {
    f.state.status = status;
    await f.ui.refresh();
    assert.equal(f.button.hidden, true);
    assert.equal(f.ui.hasPanel('one'), false);
  }
  const g = await fixture(t, {guest: true});
  assert.equal(g.calls.length, 0);
  assert.equal(g.button.hidden, true);
  assert.equal(g.ui.open('one'), undefined);
});

test('mounts the shared sandbox, filters messages, and navigates without replacing the frame', async t => {
  const f = await fixture(t, {sandbox: '/tower/visual-sandbox-deadbeefcafebabe.html'});
  await f.ui.open('one', {itemId: 'record-a'});
  const frame = f.frame();
  assert.match(frame.src, /^\/tower\/visual-sandbox-deadbeefcafebabe\.html#/);
  assert.equal(frame.attributes.sandbox, 'allow-scripts');
  assert.equal(frame.attributes.referrerpolicy, 'no-referrer');
  const id = frame.src.split('#')[1];
  f.message({type: 'tower-visual-ready', id}, {origin: 'https://example.org'});
  f.message({type: 'tower-visual-ready', id}, {source: {}});
  f.message({type: 'tower-visual-ready', id: 'wrong'});
  assert.equal(frame.messages.length, 0);
  f.message({type: 'tower-visual-ready', id});
  assert.equal(frame.messages[0].type, 'tower-visual-render');
  assert.match(frame.messages[0].html, /connect-src 'none'/);
  assert.match(frame.messages[0].html, /window\.__TOWER_PANEL_CHANNEL__ = "test-channel-1"/);
  assert.deepEqual(f.stripped, ['base', 'meta']);
  f.message({type: 'tower-ext-ready', channelId: 'wrong'});
  assert.equal(frame.hidden, true);
  f.message({type: 'tower-ext-ready'});
  assert.deepEqual(frame.messages.at(-1), {type: 'tower-ext-init', channelId: id, theme: 'classic', itemId: 'record-a'});
  await f.ui.open('one', {itemId: 'record-b'});
  assert.equal(f.frame(), frame);
  assert.equal(frame.messages.at(-1).type, 'tower-ext-navigate');
  assert.equal(frame.messages.at(-1).itemId, 'record-b');
  f.theme('peach-cat');
  assert.equal(frame.messages.at(-1).theme, 'peach-cat');
  f.message({type: 'tower-ext-escape'});
  assert.equal(find(f.body, 'dialog'), undefined);
});

test('uses the unhashed sandbox fallback and keeps a retry on page errors', async t => {
  const f = await fixture(t, {sandbox: '/tower/visual-sandbox-deadbeefcafebabe.html'});
  f.state.pageStatus = 502;
  await f.ui.open('one');
  assert.equal(f.frame(), undefined);
  const dialog = find(f.body, 'dialog');
  const status = dialog.children[1].children[0];
  assert.match(status.textContent, /加载失败/);
  f.state.pageStatus = 200;
  find(status, 'button').click();
  await flush();
  f.frame().dispatchEvent(new Event('error'));
  assert.match(f.frame().src, /^\/tower\/visual-sandbox\.html#test-channel-2$/);
});

test('forwards long RPCs, preserves upstream errors, and filters external URLs', async t => {
  const f = await fixture(t);
  const frame = await f.load();
  const rpc = {type: 'tower-ext-rpc', reqId: 'a', method: 'POST', path: 'items/run', query: null, body: {mode: 'small'}, timeoutMs: 120000};
  f.message({...rpc, channelId: 'wrong'});
  f.message({...rpc, path: '../outside'});
  assert.equal(f.calls.length, 2);
  assert.equal(frame.messages.at(-1).status, 400);
  f.message(rpc);
  await flush();
  const sent = f.calls.at(-1);
  assert.equal(sent.path, ROOT + '/one/rpc');
  assert.deepEqual(JSON.parse(sent.init.body), {method: 'POST', path: 'items/run', query: null, body: {mode: 'small'}, timeout_ms: 120000});
  const {ok, status, data, error} = frame.messages.at(-1);
  assert.deepEqual({ok, status, data, error}, {ok: false, status: 422, data: {reason: 3}, error: 'Upstream refused'});
  for (const url of ['javascript:alert(1)', '//example.org', 'https://user@host.example']) {
    f.message({type: 'tower-ext-open-url', url});
  }
  assert.equal(f.urls.length, 0);
  f.message({type: 'tower-ext-open-url', url: 'https://example.org/open'});
  assert.deepEqual(f.urls, [['https://example.org/open', '_blank', 'noopener,noreferrer']]);
  f.message({type: 'tower-ext-copy', reqId: 'b', text: 'message'});
  await flush();
  assert.deepEqual(f.copies, ['message']);
  assert.equal(frame.messages.at(-1).type, 'tower-ext-copy-reply');
  assert.equal(frame.messages.at(-1).ok, true);
});

test('switching computers aborts in-flight operations and discovers the new list', async t => {
  const f = await fixture(t);
  const frame = await f.load();
  f.state.rpc = init => new Promise((_, reject) => init.signal.addEventListener('abort', () => reject(new Error('cancelled'))));
  f.message({type: 'tower-ext-rpc', reqId: 'a', method: 'GET', path: 'items', timeoutMs: 120000});
  const request = f.calls.at(-1).init;
  const repliesBefore = frame.messages.length;
  f.state.list = [{id: 'two', title: 'Second'}];
  f.switchTo();
  assert.equal(request.signal.aborted, true);
  assert.equal(f.frame(), undefined);
  await flush();
  assert.equal(f.ui.hasPanel('one'), false);
  assert.equal(f.ui.hasPanel('two'), true);
  assert.equal(f.button.title, 'Second');
  assert.equal(frame.messages.length, repliesBefore);
});
