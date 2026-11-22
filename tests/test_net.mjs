// Transport layer (web/src/net). The direct transport must make exactly the calls the page made before
// it had a transport; the facade must keep image addresses asynchronous in shape while the direct
// transport still assigns them at once; and the bundle the page ships must set up Tatai.net before the
// legacy scripts run. No dependencies: the modules are plain ES modules and the bundle is read from the
// committed page.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import {createRequire} from 'node:module';
import {test} from 'node:test';
import {fileURLToPath} from 'node:url';
import {CLOSED, CONNECTING, OPEN, boardPath, createDirectTransport, createNet, pageBase} from '../web/src/net/index.js';
import {rawTextElements} from '../web/tools/lib/html.mjs';

const require = createRequire(import.meta.url);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const {legacy, NET_DOUBLE} = require('./harness/frontend.cjs');

// What the page did before the transport existed (web/src/legacy/fetch.js and the call sites at
// m1-6-split): requests through a fetch wrapper that prefixed the base path, uploads as fetch POSTs,
// the event stream and image addresses through boardPath().
const BEFORE = `const originalFetch=window.fetch.bind(window);
const fetch=(path,options)=>originalFetch(boardPath(path),options);
const upload=(path,photo)=>fetch(path,{method:'POST',headers:{'Content-Type':photo.type},body:photo.file});
const connect=()=>{if(typeof EventSource!=='function')return null;return new EventSource(boardPath('/api/events'))};
const imageSrc=url=>boardPath(url);`;

const PATHS = ['/api/sessions', '/api/sessions/s1/messages?since=3', '/api/host-icons/codex.png', '/assets/vendor/marked.umd.js',
  '/tasks/abc', '/?task=1', '/', '', 'api/sessions', '/apix', '/api', '/tasks', '/x/api/', 'https://example.com/api/x',
  'blob:https://example.com/1', 'data:image/png;base64,AA', null, undefined, 42];
const BASES = ['', '/board', '/condex-mini'];

// Objects made inside a vm context have that context's prototypes; compare them as plain data.
const plain = value => structuredClone(value);
function recorder(result = Promise.resolve({ok: true})) {
  const calls = [];
  const fn = (...args) => { calls.push(args); return result; };
  return {fn, calls, result};
}
class FakeEventSource {
  static made = [];
  constructor(url) { this.url = url; this.readyState = CONNECTING; FakeEventSource.made.push(this); }
  close() { this.readyState = CLOSED; }
}
// The legacy code of the old page in a vm, with the given base path and browser fetch.
function before(base, fetch) {
  const scope = {boardBase: base, window: {fetch}, EventSource: FakeEventSource};
  vm.createContext(scope);
  vm.runInContext(legacy('board-path.js') + '\n' + BEFORE, scope);
  return name => vm.runInContext(name, scope);
}

test('board paths get the base path exactly as the legacy boardPath() does', () => {
  for (const base of BASES) {
    const old = before(base, () => {})('boardPath');
    for (const p of PATHS) assert.equal(boardPath(base, p), old(p), `base ${JSON.stringify(base)}, path ${JSON.stringify(p)}`);
  }
});

test('requests and uploads reach fetch() with the same arguments as before', async () => {
  for (const base of BASES) {
    const was = recorder(), now = recorder();
    const old = before(base, was.fn);
    const transport = createDirectTransport({base, fetch: now.fn});
    const init = {cache: 'no-store'}, post = {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'};
    for (const [p, options] of [['/api/models', init], ['/api/sessions/s1/read', post], ['/api/sessions', undefined], [PATHS[13], init]]) {
      assert.equal(old('fetch')(p, options), was.result);
      assert.equal(transport.request(p, options), now.result, 'the promise fetch() returned');
    }
    const photo = {type: 'image/png', file: {name: 'a.png'}};
    old('upload')('/api/sessions/s1/uploads', photo);
    transport.upload('/api/sessions/s1/uploads', photo.file, photo.type);
    assert.deepEqual(plain(now.calls), plain(was.calls));
    now.calls.forEach(([, options], i) => assert.equal(options?.body, was.calls[i][1]?.body, 'the same body object'));
    for (const [i, [, options]] of now.calls.slice(0, 4).entries()) assert.equal(options, was.calls[i][1], 'the caller\'s options object itself');
    assert.equal(now.calls.at(-1)[1].body, photo.file);
  }
});

test('the event stream is the browser EventSource at the same address, looked up when connecting', () => {
  for (const base of BASES) {
    FakeEventSource.made = [];
    const old = before(base, () => {});
    let available = undefined;
    const transport = createDirectTransport({base, fetch: () => {}, eventSource: () => available});
    assert.equal(transport.canStream(), false, 'no EventSource: no stream, as before');
    available = FakeEventSource;
    assert.equal(transport.canStream(), true);
    const stream = transport.events('/api/events');
    const was = old('connect')();
    assert.ok(stream instanceof FakeEventSource, 'the browser object itself, with its own onopen/onmessage/onerror and readyState');
    assert.equal(stream.url, was.url);
    assert.equal(stream.url, base + '/api/events');
  }
  assert.deepEqual([CONNECTING, OPEN, CLOSED], [0, 1, 2]);
});

test('image addresses are the old ones and are applied before image() returns', async () => {
  for (const base of BASES) {
    const old = before(base, () => {});
    const net = createNet(createDirectTransport({base, fetch: () => {}}));
    for (const p of PATHS) {
      const img = {};
      const done = net.image(p, url => { img.src = url; });
      assert.equal(img.src, old('imageSrc')(p), 'assigned synchronously, as `img.src=boardPath(url)` was');
      assert.equal(await done, img.src);
    }
  }
});

test('the facade keeps image addresses asynchronous for transports that need a round trip', async () => {
  let release;
  const slow = {image: p => new Promise(resolve => { release = () => resolve('blob:' + p); })};
  const net = createNet(slow);
  const img = {};
  const done = net.image('/api/sessions/s1/uploads/a.png', url => { img.src = url; });
  assert.equal(img.src, undefined, 'not before the bytes arrived');
  release();
  assert.equal(await done, 'blob:/api/sessions/s1/uploads/a.png');
  assert.equal(img.src, 'blob:/api/sessions/s1/uploads/a.png');
  let applied = false;
  const failed = createNet({image: () => Promise.reject(new Error('offline'))}).image('/api/x', () => { applied = true; });
  assert.equal(await failed, null);
  assert.equal(applied, false, 'a failed image is not applied');
});

test('use() switches the transport for later calls', async () => {
  const first = recorder(), second = recorder();
  const net = createNet(createDirectTransport({fetch: first.fn}));
  await net.request('/api/sessions');
  const next = createDirectTransport({base: '/b', fetch: second.fn});
  net.use(next);
  assert.equal(net.transport, next);
  await net.request('/api/sessions');
  await net.upload('/api/drafts/d/uploads', 'bytes', 'image/jpeg');
  assert.deepEqual(first.calls, [['/api/sessions', undefined]]);
  assert.deepEqual(second.calls.map(c => c[0]), ['/b/api/sessions', '/b/api/drafts/d/uploads']);
});

test('the base path comes from the gateway <meta>, and fetch is captured when the transport is made', async () => {
  const doc = content => ({querySelector: s => s === 'meta[name="board-base-path"]' && content !== null ? {content} : null});
  assert.equal(pageBase(doc('/condex')), '/condex');
  assert.equal(pageBase(doc(null)), '');
  assert.equal(pageBase(doc('')), '');
  const saved = globalThis.fetch;
  const early = recorder(), late = recorder();
  try {
    globalThis.fetch = early.fn;
    const transport = createDirectTransport();
    globalThis.fetch = late.fn;
    await transport.request('/api/models');
  } finally {
    globalThis.fetch = saved;
  }
  assert.equal(early.calls.length, 1, 'the page captured window.fetch when it loaded');
  assert.equal(late.calls.length, 0);
});

test('the page runs the bundled bridge before the legacy scripts, and the bridge sets up Tatai.net', async () => {
  const page = fs.readFileSync(path.join(ROOT, 'assets/dashboard.html'), 'utf8');
  const inline = rawTextElements(page).filter(e => e.kind === 'inline');
  assert.equal(inline.length, 2, 'the module bundle and the legacy scripts');
  const [bundle, legacyScript] = inline;
  assert.ok(bundle.end < legacyScript.start && legacyScript.content.includes('const boardBase='));
  assert.ok(page.indexOf('purify.min.js') < bundle.start, 'after the vendor scripts, as the legacy script was');
  for (const base of ['/board', null]) {
    FakeEventSource.made = [];
    const calls = [];
    const context = {
      document: {querySelector: s => s === 'meta[name="board-base-path"]' && base ? {content: base} : null},
      fetch(...args) { calls.push(args); return Promise.resolve({ok: true}); },
      EventSource: FakeEventSource,
    };
    vm.createContext(context);
    vm.runInContext(bundle.content, context);
    const net = context.Tatai.net, prefix = base || '';
    const init = {cache: 'no-store'};
    await net.request('/api/sessions', init);
    await net.upload('/api/sessions/s1/uploads', 'bytes', 'image/png');
    assert.deepEqual(plain(calls), [[prefix + '/api/sessions', init], [prefix + '/api/sessions/s1/uploads', {method: 'POST', headers: {'Content-Type': 'image/png'}, body: 'bytes'}]]);
    assert.equal(calls[0][1], init, 'the caller\'s options object itself');
    assert.equal(net.canStream(), true);
    assert.equal(net.events('/api/events').url, prefix + '/api/events');
    const img = {};
    net.image('/api/host-icons/codex.png', url => { img.src = url; });
    assert.equal(img.src, prefix + '/api/host-icons/codex.png');
    assert.equal(net.transport.name, 'direct');
  }
});

test('legacy code reaches the board through the real direct transport as before', async () => {
  const calls = [];
  const fetch = (...args) => { calls.push(args); return Promise.resolve({ok: true, status: 200, text: async () => '{"sessions":[]}'}); };
  FakeEventSource.made = [];
  const net = createNet(createDirectTransport({base: '/board', fetch, eventSource: () => FakeEventSource}));
  const element = tag => ({tag, children: [], className: '', append(...n) { this.children.push(...n); }, addEventListener() {}, setAttribute() {}});
  const scope = {Tatai: {net}, boardBase: '/board', setTimeout, clearTimeout, AbortController, document: {createElement: element},
    refresh() {}, liveEvents: false, eventSource: null, pollTimer: null, kickTimer: null};
  vm.createContext(scope);
  vm.runInContext(legacy('fetch.js', 'api.js', 'host-icons.js', 'hosts.js', 'live-updates.js'), scope);
  assert.doesNotMatch(legacy('fetch.js').slice(NET_DOUBLE.length), /originalFetch|boardPath/, 'requests no longer bypass the transport');
  // A JSON read: the page's fetch wrapper, now the transport.
  assert.deepEqual(plain(await scope.fetchBoardJson('/api/sessions')), {sessions: []});
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], '/board/api/sessions');
  assert.equal(calls[0][1].cache, 'no-store');
  assert.ok(calls[0][1].signal, 'the read deadline still applies');
  // A host icon gets its board address at once.
  const icon = scope.hostIcon('codex');
  assert.equal(icon.children[0].src, '/board/api/host-icons/codex.png');
  // The event stream.
  scope.connectEvents();
  assert.equal(FakeEventSource.made.length, 1);
  assert.equal(FakeEventSource.made[0].url, '/board/api/events');
  assert.equal(typeof FakeEventSource.made[0].onmessage, 'function');
  vm.runInContext('clearTimeout(pollTimer);clearTimeout(kickTimer)', scope);
});

// Markdown images (web/src/legacy/markdown.js): the sanitized HTML is inserted with every <img> parked
// without its src, so the browser never requests the raw address; the transport then supplies it. With
// the direct transport the final src is the board address as before, assigned during renderMarkdown.
test('Markdown images get their address from the transport, never from the raw HTML', async () => {
  const hooks = {};
  const img = source => {
    const attrs = new Map([['src', source]]);
    return {tagName: 'IMG', attrs, srcAtInsert: undefined, hasAttribute: n => attrs.has(n), getAttribute: n => attrs.get(n) ?? null,
      setAttribute: (n, v) => attrs.set(n, String(v)), removeAttribute: n => attrs.delete(n)};
  };
  let images = [];
  const DOMPurify = {
    addHook(name, fn) { (hooks[name] ??= []).push(fn); },
    removeHook(name) { hooks[name]?.pop(); },
    sanitize() { for (const node of images) for (const fn of hooks.afterSanitizeAttributes ?? []) fn(node); return 'html'; },
  };
  const element = {
    set innerHTML(value) { for (const node of images) node.srcAtInsert = node.attrs.get('src'); },
    querySelectorAll: selector => (selector === 'img' ? images : []),
  };
  const render = (net, sources, inline = []) => {
    images = sources.map(img);
    const scope = {Tatai: {net}, marked: {parse: () => ''}, DOMPurify, tasks: [], hostFilter: 'all'};
    vm.createContext(scope);
    vm.runInContext(legacy('messages.js', 'markdown.js'), scope);
    scope.renderMarkdown(element, 'text', inline);
    return images;
  };
  const direct = render(createNet(createDirectTransport({base: '/board', fetch: () => {}})),
    ['/api/sessions/s/images/1/0', 'https://example.com/a.png', 'x.png'], [{source: 'x.png', url: '/api/sessions/s/images/1/1'}]);
  assert.deepEqual(direct.map(n => n.srcAtInsert), [undefined, undefined, undefined], 'no src when the HTML is inserted');
  assert.deepEqual(direct.map(n => n.attrs.get('src')), ['/board/api/sessions/s/images/1/0', 'https://example.com/a.png', '/board/api/sessions/s/images/1/1']);
  assert.ok(direct.every(n => !n.attrs.has('data-tatai-src')), 'the parked address is removed');
  assert.deepEqual(hooks.afterSanitizeAttributes, [], 'the hook is removed again');
  let release;
  const slow = render(createNet({image: path => new Promise(resolve => { release = () => resolve('blob:' + path); })}), ['/api/sessions/s/images/2/0']);
  assert.equal(slow[0].attrs.has('src'), false, 'nothing to request until the bytes arrived');
  release();
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(slow[0].attrs.get('src'), 'blob:/api/sessions/s/images/2/0');
});
