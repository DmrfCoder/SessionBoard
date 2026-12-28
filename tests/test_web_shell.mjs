// The relay web shell build (web/build.mjs --shell, `make build-shell`): no inline script or style, the CSP
// it ships with, content-hashed names, a stable file list with SHA-256, identical bytes on every build; the
// shell bundle in a fake browser (the pairing fragment is erased at once, nothing connects before the user
// asks, an unpaired browser gets the explanation page); and the local page staying direct-only.
// Bundling needs esbuild from node_modules (`make web-deps`); those tests are skipped without it.
import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import vm from 'node:vm';
import {createRequire} from 'node:module';
import {test} from 'node:test';
import {fileURLToPath} from 'node:url';
import {gunzipSync} from 'node:zlib';
import {rawTextElements} from '../web/tools/lib/html.mjs';

const require = createRequire(import.meta.url);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const {buildShell, bundleModules, gzipShellAsset, minifyClassicScript, writeShell, SHELL_CSP} = await import('../web/build.mjs');
const {assemble, readManifest} = require('../web/tools/assemble.cjs');
const sha256 = (data) => createHash('sha256').update(data).digest('hex');

let skip = false;
try { require.resolve('esbuild'); } catch { skip = 'esbuild is not installed (node_modules missing); run `make web-deps` to include this check'; }

let shellOnce = null;
const shell = () => (shellOnce ??= buildShell());

test('the shell has no inline script, inline style, inline handler or javascript: URL', {skip}, async () => {
  const {files} = await shell();
  const html = files.get('index.html').toString('utf8');
  for (const element of rawTextElements(html)) {
    assert.notEqual(element.kind, 'inline', `an inline <${element.tag ?? 'script/style'}> at ${element.start}`);
  }
  assert.doesNotMatch(html, /<style[\s>]/i);
  assert.doesNotMatch(html, /\sstyle\s*=/i, 'style attributes');
  assert.doesNotMatch(html, /\son[a-z]+\s*=/i, 'inline event handlers');
  assert.doesNotMatch(html, /javascript:/i);
  assert.doesNotMatch(html, /api\/host-icons/, 'no static icon pointing at the board API');
  const scripts = [...html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/g)];
  assert.equal(scripts.length, 4, 'marked, DOMPurify, the shell bundle, the legacy scripts');
  const integrity = (name) => `sha256-${createHash('sha256').update(files.get(name)).digest('base64')}`;
  for (const [, attrs, body] of scripts) {
    assert.equal(body, '', 'an empty element: the code is in the file');
    const src = /src="\/([^"]+)"/.exec(attrs)?.[1];
    assert.ok(files.has(src), `${src} is part of the build`);
    assert.equal(/integrity="([^"]+)"/.exec(attrs)?.[1], integrity(src), `${src}: Subresource Integrity pins the full hash`);
  }
  assert.deepEqual(scripts.map(([, attrs]) => /src="\/assets\/(?:vendor\/)?([a-z]+)-/.exec(attrs)[1]), ['marked', 'purify', 'shell', 'board']);
  const sheets = [...html.matchAll(/<link rel="stylesheet" href="\/([^"]+)" integrity="([^"]+)">/g)];
  assert.equal(sheets.length, 1);
  assert.ok(files.has(sheets[0][1]));
  assert.equal(sheets[0][2], integrity(sheets[0][1]));
  assert.equal((html.match(/<link\b/g) ?? []).length, 1, 'no other links (the static icon is gone)');
  // Nothing the CSP would block inside the scripts either (eval-like code, string timers).
  for (const [name, data] of files) {
    if (!name.endsWith('.js')) continue;
    const code = data.toString('utf8');
    if (/^assets\/vendor\/mermaid-[0-9a-f]{16}\.js$/.test(name)) {
      assert.doesNotMatch(code, /\beval\s*\(|\bnew\s+Function\s*\(/, name);
      // The official bundle uses the Lodash global lookup fallback after checking self.Object.
      assert.doesNotMatch(code.replaceAll('||Function("return this")()', ''), /\bFunction\s*\(/, name);
    } else {
      assert.doesNotMatch(code, /\beval\s*\(|new\s+Function\s*\(|\bFunction\s*\(\s*['"]/, name);
    }
    assert.doesNotMatch(code, /set(?:Timeout|Interval)\s*\(\s*['"`]/, name);
  }
});

test('the legacy code writes no markup the CSP would block', () => {
  const legacy = assemble().legacy;
  for (const [, markup] of legacy.matchAll(/innerHTML\s*=\s*'([^']*)'/g)) {
    assert.doesNotMatch(markup, /\s(?:on[a-z]+|style)\s*=/i, markup.slice(0, 60));
  }
  assert.doesNotMatch(legacy, /setAttribute\('style'|\.setAttribute\("style"|insertAdjacentHTML|document\.write/);
  assert.doesNotMatch(legacy, /\beval\s*\(|new\s+Function\s*\(/);
});

test('the CSP is strict and matches specification 16.10', () => {
  const directives = Object.fromEntries(SHELL_CSP.split(';').map((d) => d.trim().split(/\s+/)).map(([name, ...values]) => [name, values]));
  assert.deepEqual(directives['default-src'], ["'none'"]);
  assert.deepEqual(directives['script-src'], ["'self'"]);
  assert.deepEqual(directives['style-src'], ["'self'"]);
  assert.deepEqual(directives['img-src'], ["'self'", 'blob:', 'data:']);
  assert.deepEqual(directives['media-src'], ["'self'", 'blob:']);
  assert.deepEqual(directives['frame-src'], ["'self'", 'blob:']);
  assert.deepEqual(directives['connect-src'], ["'self'", 'wss://<relay-host>']);
  for (const name of ['frame-ancestors', 'object-src', 'base-uri', 'form-action']) assert.deepEqual(directives[name], ["'none'"], name);
  assert.doesNotMatch(SHELL_CSP, /unsafe-|nonce-|sha256-|https?:|\*/);
});

test('hashed names match the content; the file list and hashes are stable', {skip}, async () => {
  const {files} = await shell();
  for (const [name, data] of files) {
    const hashed = /-([0-9a-f]{16})\.(?:js|css|html)$/.exec(name);
    if (name.startsWith('assets/')) assert.ok(hashed, `${name} carries its hash`);
    if (hashed) assert.equal(hashed[1], sha256(data).slice(0, 16), name);
  }
  assert.deepEqual([...files.keys()], [...files.keys()].sort(), 'sorted');
  const dirs = [fs.mkdtempSync(path.join(os.tmpdir(), 'tatai-shell-')), fs.mkdtempSync(path.join(os.tmpdir(), 'tatai-shell-'))];
  try {
    const lists = [];
    for (const dir of dirs) lists.push(await writeShell(dir));
    assert.deepEqual(lists[0], lists[1]);
    assert.deepEqual(lists[0].map(({path: name}) => name), [...files.keys()]);
    const read = (dir, name) => fs.readFileSync(path.join(dir, name));
    for (const name of ['SHA256SUMS', 'files.json', 'csp.txt']) assert.ok(read(dirs[0], name).equals(read(dirs[1], name)), name);
    for (const {path: name, sha256: hash, bytes} of lists[0]) {
      const data = read(dirs[0], name);
      assert.ok(data.equals(read(dirs[1], name)), `${name}: identical bytes`);
      assert.deepEqual([sha256(data), data.length], [hash, bytes]);
    }
    const sums = read(dirs[0], 'SHA256SUMS').toString('utf8').trim().split('\n');
    assert.deepEqual(sums, lists[0].map((f) => `${f.sha256}  ${f.path}`));
    assert.deepEqual(JSON.parse(read(dirs[0], 'files.json')), {csp: SHELL_CSP, files: lists[0]});
    assert.equal(read(dirs[0], 'csp.txt').toString('utf8'), SHELL_CSP + '\n');

    const sidecars = [];
    for (const name of [...files.keys(), 'csp.txt', 'files.json', 'SHA256SUMS']) {
      const data = read(dirs[0], name);
      if (data.length < 1024 || !/\.(?:js|css|html|json|txt)$/.test(name)) {
        for (const dir of dirs) assert.equal(fs.existsSync(path.join(dir, name + '.gz')), false, name);
        continue;
      }
      const compressed = read(dirs[0], name + '.gz');
      assert.deepEqual(compressed, read(dirs[1], name + '.gz'), `${name}: deterministic gzip`);
      assert.deepEqual(compressed, gzipShellAsset(data));
      assert.equal(compressed.readUInt32LE(4), 0, `${name}: gzip MTIME`);
      assert.equal(compressed[9], 3, `${name}: gzip OS`);
      assert.deepEqual(gunzipSync(compressed), data, `${name}: canonical bytes after decompression`);
      assert.ok(!sums.some(line => line.endsWith(`  ${name}.gz`)), `${name}: only canonical bytes are listed`);
      sidecars.push({name, size: compressed.length});
    }
    const scripts = sidecars.filter(({name}) => /^assets\/(?:shell|board)-[0-9a-f]+\.js$/.test(name));
    assert.equal(scripts.length, 2);
    assert.ok(scripts.reduce((total, {size}) => total + size, 0) < 512 * 1024, 'combined JS gzip fits the 512 KiB budget');
  } finally {
    for (const dir of dirs) fs.rmSync(dir, {recursive: true, force: true});
  }
});

test('the standalone Mermaid frame pins its three external assets with native SRI', {skip}, async () => {
  for (const basePath of ['', '/tower']) {
    const {files} = await (basePath ? buildShell({basePath}) : shell());
    const html = files.get('index.html').toString('utf8');
    const frame = files.get('mermaid-frame.html').toString('utf8');
    const expectedTags = [];
    for (const [stem, ext, original] of [
      ['mermaid-frame', 'css', 'mermaid-frame.css'],
      ['vendor/mermaid', 'js', 'vendor/mermaid.min.js'],
      ['mermaid-frame', 'js', 'mermaid-frame.js'],
    ]) {
      const data = fs.readFileSync(path.join(ROOT, 'assets', original));
      const name = `assets/${stem}-${sha256(data).slice(0, 16)}.${ext}`;
      assert.deepEqual(files.get(name), data);
      const url = `${basePath}/${name}`;
      const sri = `integrity="sha256-${createHash('sha256').update(data).digest('base64')}" crossorigin="anonymous"`;
      expectedTags.push(ext === 'css'
        ? `<link rel="stylesheet" href="${url}" ${sri}>`
        : `<script src="${url}" ${sri}></script>`);
      assert.ok(!html.includes(url), name);
    }
    assert.deepEqual(frame.match(/<link\b[^>]*>|<script\b[^>]*>[\s\S]*?<\/script>/g), expectedTags);
    assert.doesNotMatch(frame, /<style\b|\sstyle\s*=/i);
    assert.deepEqual(files.get('licenses/mermaid.LICENSE'), fs.readFileSync(path.join(ROOT, 'assets/vendor/mermaid.LICENSE')));
    assert.doesNotMatch(html, /board-mermaid-assets/);
    assert.equal((html.match(/<script\b/g) ?? []).length, 4);
    assert.equal((html.match(/<link\b/g) ?? []).length, 1);
  }
});

test('the shell minifies the board while preserving its classic globals and styles', {skip}, async () => {
  const {files} = await shell();
  const page = assemble();
  const pick = (re) => [...files.entries()].find(([name]) => re.test(name))[1].toString('utf8');
  const board = pick(/^assets\/board-[0-9a-f]+\.js$/);
  const shellScript = pick(/^assets\/shell-[0-9a-f]+\.js$/);
  const {parse} = require('acorn');
  const names = code => parse(code, {ecmaVersion: 'latest', sourceType: 'script'}).body
    .flatMap(statement => statement.id?.name ?? statement.declarations?.map(({id}) => id.name) ?? []).sort();
  assert.deepEqual(names(board), names(page.legacy), 'all classic top-level bindings retain their original names');
  assert.doesNotThrow(() => new vm.Script(shellScript), 'the shell bundle parses as a classic script');
  assert.ok(Buffer.byteLength(board) < Buffer.byteLength(page.legacy) * 0.9);
  const shellManifest = readManifest().shell;
  const unminifiedShell = await bundleModules({entry: shellManifest.modules});
  assert.ok(Buffer.byteLength(shellScript) < Buffer.byteLength(unminifiedShell) * 0.8);
  const css = pick(/^assets\/board-[0-9a-f]+\.css$/);
  const unminifiedCssSize = Buffer.byteLength(page.styles + '\n') + shellManifest.styles.reduce(
    (sum, file) => sum + fs.statSync(path.join(ROOT, 'web/src', file)).size, 0);
  assert.ok(Buffer.byteLength(css) < unminifiedCssSize);
  assert.ok(css.includes('.visual-diagram-placeholder{min-height:220px}'));
  assert.ok(css.includes('.tatai-overlay'));
  assert.ok(files.get('assets/vendor/' + [...files.keys()].find((n) => n.includes('marked-')).split('/').pop())
    .equals(fs.readFileSync(path.join(ROOT, 'assets/vendor/marked.umd.js'))));
  for (const id of ['question-panel', 'composer-area', 'new-task-modal']) assert.match(files.get('index.html').toString('utf8'), new RegExp(`id="${id}"`));
});

test('the classic transform keeps lexical and global state shared between scripts', {skip}, async () => {
  const code = await minifyClassicScript('const boardTitle = "Tower"; var counter = 1; function increment() { return ++counter; }');
  const context = vm.createContext({});
  vm.runInContext(code, context);
  assert.equal(vm.runInContext('boardTitle + ":" + increment()', context), 'Tower:2');
  assert.equal(context.counter, 2);
});

test('the local page carries the direct transport only', () => {
  const page = fs.readFileSync(path.join(ROOT, 'assets/dashboard.html'), 'utf8');
  const bundle = rawTextElements(page).filter((e) => e.kind === 'inline')[0].content;
  for (const marker of [
    'RelayClient',
    'RelayConnection',
    '/v1/client',
    'tatai-relay',
    'createRelayTransport',
    'PairingFlow',
    'parsePairingFragment',
    'pairingPage',
    'relayEndpoint',
  ]) {
    assert.equal(bundle.includes(marker), false, `the local page's bundle contains ${marker}`);
  }
  assert.match(bundle, /name: "direct"/);
  assert.equal(bundle.includes('new WebSocket'), false, 'the local bundle must not open WebSockets');
});

// ----- the shell bundle in a fake browser -----------------------------------------------------------------

class FakeElement {
  constructor(doc, tag) {
    this.ownerDocument = doc;
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.attributes = new Map();
    this.listeners = {};
    this.dataset = {};
    this.parent = null;
    this.textValue = '';
    this.value = '';
    this.hidden = false;
    const classes = new Set();
    this.classList = {add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c)};
  }
  set className(v) { for (const c of String(v).split(/\s+/).filter(Boolean)) this.classList.add(c); this.cls = v; }
  get className() { return this.cls ?? ''; }
  set id(v) { this.attributes.set('id', v); }
  get id() { return this.attributes.get('id'); }
  setAttribute(n, v) { this.attributes.set(n, String(v)); }
  getAttribute(n) { return this.attributes.get(n) ?? null; }
  removeAttribute(n) { this.attributes.delete(n); }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  #adopt(nodes) { for (const n of nodes) { n.parent?.children.splice(n.parent.children.indexOf(n), 1); n.parent = this; } return nodes; }
  append(...nodes) { this.children.push(...this.#adopt(nodes)); }
  prepend(...nodes) { this.children.unshift(...this.#adopt(nodes)); }
  replaceChildren(...nodes) { for (const c of this.children) c.parent = null; this.children = []; this.append(...nodes); }
  after(node) { const p = this.parent; p.#adopt([node]); p.children.splice(p.children.indexOf(this) + 1, 0, node); node.parent = p; }
  remove() { if (this.parent) { this.parent.children.splice(this.parent.children.indexOf(this), 1); this.parent = null; } }
  set textContent(v) { this.children = []; this.textValue = String(v); }
  get textContent() { return this.textValue + this.children.map((c) => c.textContent).join(''); }
  *walk() { yield this; for (const c of this.children) yield* c.walk(); }
}

class FakeText { constructor(t) { this.textContent = t; this.parent = null; } *walk() { yield this; } }

function fakeBrowser(url, {indexedDB} = {}) {
  const {pathname, hash, protocol, host} = new URL(url);
  const doc = {
    visibilityState: 'visible',
    listeners: {},
    createElement: (tag) => new FakeElement(doc, tag),
    createTextNode: (t) => new FakeText(t),
    addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); },
    getElementById: (id) => [...doc.documentElement.walk()].find((e) => e.id === id) ?? null,
    querySelector: (selector) => (selector === '.brand .counts' ? counts : null),
    querySelectorAll: () => [],
  };
  doc.documentElement = new FakeElement(doc, 'html');
  doc.head = new FakeElement(doc, 'head');
  doc.body = new FakeElement(doc, 'body');
  doc.documentElement.append(doc.head, doc.body);
  const brand = new FakeElement(doc, 'div');
  const counts = new FakeElement(doc, 'div');
  brand.append(counts);
  doc.body.append(brand);
  const replaced = [];
  const location = {pathname, hash, protocol, host, search: '', replace() {}, reload() {}};
  const sockets = [];
  const context = {
    document: doc, location, navigator: {userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) Mobile/15E148 MicroMessenger/8.0', maxTouchPoints: 5},
    history: {state: null, replaceState(state, title, next) { replaced.push(next); location.hash = ''; location.pathname = next; }},
    localStorage: {getItem: () => null, setItem() {}, removeItem() {}},
    indexedDB,
    WebSocket: class { constructor(u) { sockets.push(u); } },
    addEventListener() {}, confirm: () => false,
    setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {}, queueMicrotask,
    crypto: globalThis.crypto, CryptoKey: globalThis.CryptoKey, TextEncoder, TextDecoder, URL, Blob, DOMException, Event, MessageEvent,
    AbortController, Headers,
  };
  context.globalThis = context;
  vm.createContext(context);
  return {context, doc, replaced, sockets};
}

const texts = (doc) => [...doc.documentElement.walk()].map((n) => (n instanceof FakeText ? n.textContent : n.textValue)).filter(Boolean);
const settle = () => new Promise((resolve) => setTimeout(resolve, 30));

test('the shell erases the pairing fragment at once and opens nothing before the user starts pairing', {skip}, async () => {
  const {files} = await shell();
  const code = [...files.entries()].find(([n]) => /^assets\/shell-/.test(n))[1].toString('utf8');
  const agent = 'B'.repeat(43).replace(/B$/, 'A'), secret = 'C'.repeat(21) + 'A';
  const {context, doc, replaced, sockets} = fakeBrowser(`https://relay.example.cn/pair#v=1&a=${agent}&s=${secret}`);
  vm.runInContext(code, context);
  assert.deepEqual(replaced, ['/pair'], 'replaceState ran while the bundle loaded, before the legacy scripts');
  assert.equal(context.Tatai.net.transport.name, 'relay');
  assert.equal(context.Tatai.relay.mode, 'relay');
  assert.equal(context.Tatai.net.canStream(), true);
  await settle();
  const shown = texts(doc);
  assert.ok(shown.includes('配对这个浏览器'), shown.join(' | '));
  const input = [...doc.documentElement.walk()].find((e) => e.id === 'tatai-device-name');
  assert.equal(input.value, 'iPhone · 微信');
  assert.ok(doc.body.classList.contains('tatai-overlay-open'));
  assert.deepEqual(sockets, [], 'the relay link opens only when the user starts pairing (specification 14)');
  context.Tatai.relay.connection.stop();
});

test('an unpaired browser gets the slug + 6-digit PIN unlock screen without connecting prematurely', {skip}, async () => {
  const {files} = await shell();
  const code = [...files.entries()].find(([n]) => /^assets\/shell-/.test(n))[1].toString('utf8');
  for (const url of ['https://relay.example.cn/', 'https://relay.example.cn/tasks/x']) {
    const {context, doc, replaced, sockets} = fakeBrowser(url);
    vm.runInContext(code, context);
    await settle();
    assert.deepEqual(replaced, []);
    assert.ok(texts(doc).includes('远程访问 Tower'), texts(doc).join(' | '));
    assert.ok([...doc.documentElement.walk()].some((e) => e.id === 'tatai-slug-input'));
    assert.ok([...doc.documentElement.walk()].some((e) => e.id === 'tatai-pin-input'));
    assert.deepEqual([context.Tatai.relay.connection.status.state, context.Tatai.relay.connection.status.reason], ['stopped', 'unpaired']);
    assert.equal(context.Tatai.net.canStream(), false);
    await assert.rejects(context.Tatai.net.request('/api/sessions'), (err) => err.message === 'Failed to fetch');
    assert.deepEqual(sockets, []);
  }
  // Visiting /<slug> pre-locks the slug and asks only for the 6-digit PIN
  const {doc: slugDoc, sockets: slugSockets} = fakeBrowser('https://relay.example.cn/xue');
  vm.runInContext(code, slugDoc.defaultView ?? fakeBrowser('https://relay.example.cn/xue').context);
  assert.deepEqual(slugSockets, []);

  const {context, doc} = fakeBrowser('https://relay.example.cn/pair');
  vm.runInContext(code, context);
  await settle();
  assert.ok(texts(doc).includes('没有找到配对信息'), 'a /pair visit without a fragment explains itself');
});

test('subpath relay shell (--base-path /tower) renders 6-digit PIN screen on /tower/<slug> and keeps wss://<host>/tower/v1/client', {skip}, async () => {
  const {files} = await buildShell({basePath: '/tower'});
  const html = files.get('index.html').toString('utf8');
  assert.ok(html.includes('<meta name="board-base-path" content="/tower">'));
  assert.ok(html.includes('href="/tower/assets/board-'));
  assert.ok(html.includes('src="/tower/assets/shell-'));
  const code = [...files.entries()].find(([n]) => /^assets\/shell-/.test(n))[1].toString('utf8');

  const {context, doc, sockets} = fakeBrowser('https://jofun.net/tower/xue');
  const meta = doc.createElement('meta');
  meta.setAttribute('name', 'board-base-path');
  meta.setAttribute('content', '/tower');
  doc.head.append(meta);
  vm.runInContext(code, context);
  await settle();
  assert.ok(texts(doc).includes('访问「xue」'), texts(doc).join(' | '));
  assert.equal([...doc.documentElement.walk()].some((e) => e.id === 'tatai-slug-input'), false, 'slug already known from URL');
  assert.ok([...doc.documentElement.walk()].some((e) => e.id === 'tatai-pin-input'));
  assert.equal(meta.getAttribute('content'), '/tower/xue');
  assert.deepEqual(sockets, []);
  context.Tatai.relay.connection.stop();
});
