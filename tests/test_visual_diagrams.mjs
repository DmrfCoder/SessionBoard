import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync } from 'node:fs';
import { createServer } from 'node:http';
import { homedir } from 'node:os';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { classifyVisualCodeBlock, closeUnclosedVisualFences } from '../web/src/visual/detect.js';
import { createVisualRenderer } from '../web/src/visual/index.js';
import { buildShell } from '../web/build.mjs';

const root = fileURLToPath(new URL('..', import.meta.url));
const file = name => readFileSync(path.join(root, name), 'utf8');

test('identifies explicit visual fences and only visual full HTML documents', () => {
  for (const [language, body, expected] of [
    ['HTML-Visual', '<button>Toggle</button>', 'html'],
    ['SVG', '<svg/>', 'svg'],
    ['html', '  <!DoCtYpE html><html><STYLE>p{color:blue}</STYLE></html>', 'html'],
    ['html', '<html><body><canvas></canvas></body></html>', 'html'],
    ['html', '<html><svg/></html>', 'html'],
    ['html', '<html><script></script></html>', 'html'],
    ['html', '<html><p title="a > b" STYLE \t= "color: blue">text</p></html>', 'html'],
    ['html', '<div style="color:blue">sample</div>', null],
    ['html', '<htmlish><style>p{}</style></htmlish>', null],
    ['html', '<html><!-- <style>p{}</style><p style="x"> --><p>example</p></html>', null],
    ['html', '<html><p title="style = red <canvas>">text</p></html>', null],
    ['html', '<html><title><svg/> </title><textarea><script></textarea></html>', null],
    ['html', '<html><p data-style="red" style>text</p></html>', null],
    ['html', '<html><!-- unclosed <style>unsafe', null],
    ['text', '<html><style>p{}</style></html>', null],
  ]) assert.equal(classifyVisualCodeBlock(language, body), expected, body);
  const repeated = '<html>' + '<div title="<script>" x=">">'.repeat(20000) + '<svg/></html>';
  assert.equal(classifyVisualCodeBlock('html', repeated), 'html');
});

test('closes unclosed svg and html-visual fences when followed by trailing markdown prose', () => {
  const unclosedSvg = 'Intro\n\n```svg\n<svg viewBox="0 0 100 40"><rect width="10" height="10"/></svg>\n\n### Summary\n- item';
  assert.equal(
    closeUnclosedVisualFences(unclosedSvg),
    'Intro\n\n```svg\n<svg viewBox="0 0 100 40"><rect width="10" height="10"/></svg>\n```\n\n\n### Summary\n- item',
  );
  const closedSvg = '```svg\n<svg><rect/></svg>\n```\n\n### Summary';
  assert.equal(closeUnclosedVisualFences(closedSvg), closedSvg);
  const nestedSvg = '```svg\n<svg><svg><rect/></svg></svg>\n\nTrailing';
  assert.equal(
    closeUnclosedVisualFences(nestedSvg),
    '```svg\n<svg><svg><rect/></svg></svg>\n```\n\n\nTrailing',
  );
  const streamingSvg = '```svg\n<svg><rect width="10" height="10"/>';
  assert.equal(closeUnclosedVisualFences(streamingSvg), streamingSvg);
  const unclosedHtml = '```html-visual\n<html><body><p>hi</p></body></html>\n\nAfter';
  assert.equal(
    closeUnclosedVisualFences(unclosedHtml),
    '```html-visual\n<html><body><p>hi</p></body></html>\n```\n\n\nAfter',
  );
});

const visualLauncher = Buffer.from(file('assets/visual-sandbox.html'));
const visualLauncherName = `visual-sandbox-${createHash('sha256').update(visualLauncher).digest('hex').slice(0, 16)}.html`;

test('includes byte-identical legacy and hashed launchers and declares the hashed path', async () => {
  for (const basePath of ['', '/tower']) {
    const { files } = await buildShell({ basePath });
    assert.deepEqual(files.get('visual-sandbox.html'), visualLauncher);
    assert.deepEqual(files.get(visualLauncherName), visualLauncher);
    const html = files.get('index.html').toString();
    assert.ok(html.includes(`<meta name="board-visual-sandbox" content="${basePath}/${visualLauncherName}">\n  <title>Tower</title>`));
    assert.equal(html.includes('name="board-base-path"'), Boolean(basePath));
  }
});

test('renderer binds messages to the opaque frame and channel, sends once, and discards late messages', () => {
  const listeners = new Map();
  const sent = [];
  const frame = {
    setAttribute(name, value) { this[name] = value; },
    contentWindow: { postMessage(data, target) { sent.push({ data, target }); } },
    remove() { this.isConnected = false; },
  };
  const container = { append(node) { node.isConnected = true; } };
  const document = { createElement() { return frame; } };
  const window = {
    DOMParser: class {
      parseFromString() {
        return {
          querySelectorAll: () => [],
          head: { prepend() {} },
          documentElement: { outerHTML: '<html></html>' },
          createElement: () => ({}),
        };
      }
    },
    crypto: { randomUUID: () => 'channel-id' },
    setTimeout: () => 1,
    clearTimeout() {},
    addEventListener(type, listener) { listeners.set(type, listener); },
    removeEventListener(type, listener) {
      assert.equal(listeners.get(type), listener);
      listeners.delete(type);
    },
  };
  const visual = createVisualRenderer({ window, document, basePath: '/tower' });
  const unmount = visual.mountHtml(container, '<button>Graph</button>');
  const listener = listeners.get('message');
  function receive(type, { id = 'channel-id', source = frame.contentWindow, origin = 'null', height } = {}) {
    listener({ data: { id, type: 'tower-visual-' + type, height }, source, origin });
  }
  assert.equal(frame.sandbox, 'allow-scripts');
  assert.equal(frame.referrerPolicy, 'no-referrer');
  assert.equal(frame.src, '/tower/visual-sandbox.html#channel-id');
  receive('ready', { id: 'wrong-channel' });
  receive('ready', { source: {} });
  receive('ready', { origin: 'https://example.invalid' });
  receive('height', { height: 555 });
  assert.equal(frame.height, '220');
  assert.deepEqual(sent, []);

  receive('ready');
  receive('ready');
  assert.deepEqual(sent, [{
    data: { id: 'channel-id', type: 'tower-visual-render', html: '<!doctype html>\n<html></html>' }, target: '*',
  }]);
  receive('height', { height: 2000 });
  assert.equal(frame.height, '720');
  receive('height', { height: Infinity });
  assert.equal(frame.height, '720');
  unmount();
  receive('height', { height: 300 });
  assert.equal(frame.height, '720');
  assert.equal(listeners.size, 0);
  let escapes = 0;
  const close = visual.mountHtml(container, '', { mode: 'lightbox', onEscape: () => { escapes++; close(); } });
  receive('escape');
  assert.equal(escapes, 0);
  receive('ready');
  receive('escape');
  assert.equal(escapes, 1);
  assert.equal(frame.isConnected, false);
  assert.equal(listeners.size, 0);
  visual.dispose();
});

function visualFixture({ intersectionObserver = true, sandboxMeta, ...options } = {}) {
  const listeners = new Map();
  const timers = new Map();
  const tags = new Map();
  const observed = new Set();
  const observers = [];
  let parsed = 0;
  let createdFrames = 0;
  let nextTimer = 0;

  class Element {
    children = [];
    events = new Map();
    #classes = new Set();
    classList = {
      add: name => this.#classes.add(name),
      remove: name => this.#classes.delete(name),
      contains: name => this.#classes.has(name),
    };
    style = {};
    isConnected = false;
    setAttribute(name, value) { this[name] = value; }
    addEventListener(type, listener) { this.events.set(type, listener); }
    removeEventListener(type, listener) {
      if (this.events.get(type) === listener) this.events.delete(type);
    }
    append(child) {
      this.children.push(child);
      child.parent = this;
      child.isConnected = this.isConnected;
      if (child.isConnected) child.connectedCallback?.();
    }
    remove() {
      if (!this.parent) return;
      this.parent.children = this.parent.children.filter(child => child !== this);
      this.parent = null;
      this.isConnected = false;
      this.disconnectedCallback?.();
    }
  }
  const window = {
    HTMLElement: Element,
    customElements: { get: tag => tags.get(tag), define: (tag, ctor) => tags.set(tag, ctor) },
    DOMParser: class {
      constructor() { parsed++; }
      parseFromString() {
        return { querySelectorAll: () => [], head: { prepend() {} }, documentElement: { outerHTML: '<html></html>' }, createElement: () => ({}) };
      }
    },
    crypto: { randomUUID: () => `channel-${createdFrames + 1}` },
    setTimeout(callback, ms) { timers.set(++nextTimer, { callback, ms }); return nextTimer; },
    clearTimeout(id) { timers.delete(id); },
    addEventListener(type, listener) { listeners.set(type, listener); },
    removeEventListener(type, listener) {
      assert.equal(listeners.get(type), listener);
      listeners.delete(type);
    },
  };
  if (intersectionObserver) {
    window.IntersectionObserver = class {
      constructor(callback, options) { observers.push({ callback, options }); }
      observe(host) { observed.add(host); }
      unobserve(host) { observed.delete(host); }
      disconnect() { observed.clear(); }
    };
  }
  const document = {
    querySelector: selector => selector === 'meta[name="board-visual-sandbox"]' && sandboxMeta !== undefined ? { content: sandboxMeta } : null,
    createElement(tag) {
      const node = new (tags.get(tag) || Element)();
      if (tag === 'iframe') {
        createdFrames++;
        node.contentWindow = { postMessage() {} };
      }
      return node;
    },
  };
  const visual = createVisualRenderer({ window, document, ...options });
  const container = new Element();
  container.isConnected = true;
  return {
    visual, container, observed, observers, listeners, timers,
    get createdFrames() { return createdFrames; },
    get parsed() { return parsed; },
    add(options) {
      const unmount = visual.mountHtml(container, '<button>Graph</button>', options);
      return { host: container.children.at(-1), unmount };
    },
    visibility(...changes) {
      observers[0].callback(changes.map(([target, isIntersecting]) => ({ target, isIntersecting })));
    },
    receive(frame, type, height) {
      listeners.get('message')({
        data: { id: frame.src.split('#')[1], type: 'tower-visual-' + type, height },
        origin: 'null', source: frame.contentWindow,
      });
    },
  };
}

test('chat frames use one observer and do no frame, parse or timeout work before entering', () => {
  const fixture = visualFixture();
  const { host } = fixture.add();
  const removed = fixture.add();
  fixture.visibility([host, false]);
  assert.equal(fixture.observers.length, 1);
  assert.equal(fixture.observers[0].options.rootMargin, '400px 0px');
  assert.deepEqual([...fixture.observed], [host, removed.host]);
  assert.equal(host.classList.contains('visual-diagram-placeholder'), true);
  assert.deepEqual([fixture.createdFrames, fixture.parsed, fixture.timers.size, fixture.listeners.size], [0, 0, 0, 0]);

  removed.unmount();
  assert.equal(fixture.observed.has(removed.host), false);
  fixture.visibility([removed.host, true]);
  assert.equal(fixture.createdFrames, 0);
  fixture.visibility([host, true], [host, true]);
  fixture.visibility([host, true]);
  assert.deepEqual([fixture.createdFrames, fixture.parsed, fixture.timers.size, fixture.listeners.size], [1, 1, 1, 1]);
  assert.equal(host.classList.contains('visual-diagram-placeholder'), false);

  const pending = fixture.add().host;
  fixture.visual.dispose();
  fixture.visibility([pending, true], [host, true]);
  assert.deepEqual([fixture.createdFrames, fixture.observed.size, fixture.timers.size, fixture.listeners.size], [1, 0, 0, 0]);
  assert.equal(host.children.length, 0);
});

test('lightbox and browsers without an intersection observer mount immediately', () => {
  for (const [intersectionObserver, mode] of [[true, 'lightbox'], [false, 'chat']]) {
    const fixture = visualFixture({ intersectionObserver });
    const { host, unmount } = fixture.add({ mode });
    assert.equal(host.children.length, 1);
    assert.equal(fixture.observers.length, 0);
    assert.deepEqual([fixture.parsed, fixture.timers.size, fixture.listeners.size], [1, 1, 1]);
    unmount();
    assert.deepEqual([host.children.length, fixture.timers.size, fixture.listeners.size], [0, 0, 0]);
  }
});

test('the chat pool evicts the least recently visible offscreen frame and preserves its height', () => {
  const fixture = visualFixture({ maxActiveChatFrames: 3, lazyRootMargin: '40px 0px' });
  const [first, second, third, fourth] = Array.from({ length: 4 }, () => fixture.add().host);
  const lightbox = fixture.add({ mode: 'lightbox' }).host;
  assert.equal(fixture.observers[0].options.rootMargin, '40px 0px');
  fixture.visibility([first, true], [second, true], [third, true]);
  const [oldSecond] = second.children;
  fixture.receive(oldSecond, 'ready');
  fixture.receive(oldSecond, 'height', 410.1);
  fixture.visibility([first, false], [second, false]);
  fixture.visibility([first, true]);
  fixture.visibility([first, false], [fourth, true]);
  assert.deepEqual([first, second, third, fourth, lightbox].map(host => host.children.length), [1, 0, 1, 1, 1]);
  assert.equal(second.classList.contains('visual-diagram-placeholder'), true);
  assert.equal(second.style.minHeight, '411px');
  assert.equal(fixture.observed.has(second), true);

  fixture.visibility([second, true], [first, true]);
  assert.deepEqual([first, second, third, fourth, lightbox].map(host => host.children.length), [1, 1, 1, 1, 1]);
  const [newSecond] = second.children;
  assert.notEqual(newSecond.src, oldSecond.src);
  assert.equal(second.style.minHeight, '411px');
  assert.equal(newSecond.height, '220');
  fixture.receive(newSecond, 'ready');
  fixture.receive(newSecond, 'height', 220);
  assert.equal(second.style.minHeight, '');
  fixture.visibility([third, false]);
  assert.equal(third.children.length, 0);
  assert.equal(fixture.timers.size, 3);
  fixture.visual.dispose();
  assert.deepEqual([fixture.observed.size, fixture.timers.size, fixture.listeners.size], [0, 0, 0]);
});

test('sandbox meta accepts canonical same-origin launchers and falls back to the board base', () => {
  const hashed = '/tower/visual-sandbox-c0ffee1234567890.html';
  for (const [sandboxMeta, basePath, expected, sandboxUrl] of [
    [hashed, '/custom', hashed],
    ['/tasks/session/visual-sandbox.html', undefined, '/tasks/session/visual-sandbox.html'],
    [undefined, '/custom/', '/custom/visual-sandbox.html'],
    [undefined, undefined, '/visual-sandbox.html'],
    [hashed, '/custom', '/explicit/visual-sandbox.html', '/explicit/visual-sandbox.html'],
    ...[
      'https://evil.test/visual-sandbox.html', '//evil.test/visual-sandbox.html', '/\\evil.test/visual-sandbox.html',
      '/\\[invalid]/visual-sandbox.html', '/\t/[invalid]/visual-sandbox.html', '/tower/%xx/visual-sandbox.html',
      '/tower//visual-sandbox.html', '/tower/%2f/visual-sandbox.html', '/tower/../visual-sandbox.html',
      '/tower/%2e%2e/visual-sandbox.html', '/tower/visual-sandbox.html\n', '/tower/other.html',
      hashed + '?query', hashed + '#fragment', 'visual-sandbox.html', '/visual-sandbox-C0FFEE1234567890.html',
    ].map(path => [path, '/tower', '/tower/visual-sandbox.html']),
  ]) {
    const fixture = visualFixture({ sandboxMeta, basePath, sandboxUrl });
    const { host } = fixture.add({ mode: 'lightbox' });
    assert.equal(host.children[0].src, `${expected}#channel-1`, sandboxMeta);
    fixture.visual.dispose();
  }
});

test('initialization timeout detaches the host, observer, frame, message listener and timer', () => {
  const fixture = visualFixture({ initTimeoutMs: 750 });
  let errors = 0;
  const { host } = fixture.add({ onError: () => errors++ });
  fixture.visibility([host, true]);
  const [{ callback, ms }] = fixture.timers.values();
  assert.equal(ms, 750);
  callback();
  assert.equal(errors, 1);
  assert.equal(host.isConnected, false);
  fixture.visibility([host, true]);
  assert.deepEqual([fixture.createdFrames, host.children.length, fixture.observed.size, fixture.timers.size, fixture.listeners.size], [1, 0, 0, 0, 0]);
});

const hashedSandbox = '/tower/visual-sandbox-c0ffee1234567890.html';

test('a hashed launcher that loads without ready falls back and remembers the working URL', () => {
  const fixture = visualFixture({ sandboxMeta: hashedSandbox, loadFallbackDelayMs: 40 });
  let errors = 0;
  const { host } = fixture.add({ onError: () => errors++ });
  fixture.visibility([host, true]);
  const [first] = host.children;
  first.events.get('load')();
  first.events.get('load')();
  assert.deepEqual([...fixture.timers.values()].map(timer => timer.ms), [10000, 40]);
  [...fixture.timers.values()][1].callback();
  const [fallback] = host.children;
  assert.equal(first.isConnected, false);
  assert.equal(first.events.size, 0);
  assert.equal(fallback.src, '/tower/visual-sandbox.html#channel-2');
  fixture.receive(first, 'ready');
  assert.equal(fixture.timers.size, 1, 'stale ready cannot complete the new attempt');
  fixture.receive(fallback, 'ready');
  fixture.receive(fallback, 'height', 386);
  assert.equal(fallback.height, '386');
  assert.equal(fixture.timers.size, 0);
  assert.equal(errors, 0);

  const next = fixture.add();
  fixture.visibility([next.host, true]);
  assert.equal(next.host.children[0].src, '/tower/visual-sandbox.html#channel-3');
  assert.equal(next.host.children[0].events.size, 0);
  fixture.visual.dispose();
});

test('both launcher timeouts report one error and release the host', () => {
  const fixture = visualFixture({ sandboxMeta: hashedSandbox, initTimeoutMs: 500 });
  let errors = 0;
  const { host } = fixture.add({ onError: () => errors++ });
  fixture.visibility([host, true]);
  const [first] = host.children;
  const [firstTimer] = fixture.timers.values();
  firstTimer.callback();
  assert.equal(errors, 0);
  assert.equal(host.children[0].src, '/tower/visual-sandbox.html#channel-2');
  const [secondTimer] = fixture.timers.values();
  assert.equal(secondTimer.ms, 500);
  secondTimer.callback();
  firstTimer.callback();
  secondTimer.callback();
  assert.equal(errors, 1);
  assert.equal(host.isConnected, false);
  assert.deepEqual([first.events.size, host.children.length, fixture.observed.size, fixture.timers.size, fixture.listeners.size], [0, 0, 0, 0, 0]);
});

for (const phase of ['grace', 'fallback']) {
  for (const cancel of ['unmount', 'dispose']) {
    test(`${cancel} releases the ${phase} attempt without reporting failure`, () => {
      const fixture = visualFixture({ sandboxMeta: hashedSandbox });
      let errors = 0;
      const { host, unmount } = fixture.add({ onError: () => errors++ });
      fixture.visibility([host, true]);
      const [first] = host.children;
      first.events.get('load')();
      if (phase === 'fallback') first.events.get('error')();
      const [active] = host.children;
      assert.equal(active.src, phase === 'fallback' ? '/tower/visual-sandbox.html#channel-2' : hashedSandbox + '#channel-1');
      const pending = [...fixture.timers.values()];
      if (cancel === 'unmount') unmount();
      else fixture.visual.dispose();
      for (const { callback } of pending) callback();
      assert.deepEqual([errors, first.events.size, active.events.size, host.children.length, fixture.observed.size,
        fixture.timers.size, fixture.listeners.size], [0, 0, 0, 0, 0, 0, 0]);
    });
  }
}

test('ready from a hashed launcher cancels the grace timer and retains the hashed URL', () => {
  const fixture = visualFixture({ sandboxMeta: hashedSandbox });
  const { host } = fixture.add();
  fixture.visibility([host, true]);
  const [frame] = host.children;
  frame.events.get('load')();
  fixture.receive(frame, 'ready');
  assert.deepEqual([fixture.timers.size, frame.events.size], [0, 0]);
  const next = fixture.add();
  fixture.visibility([next.host, true]);
  assert.equal(next.host.children[0].src, hashedSandbox + '#channel-2');
  fixture.visual.dispose();
});

function cachedChromium() {
  if (process.env.TOWER_UI_BROWSER) return process.env.TOWER_UI_BROWSER;
  for (const cache of [
    path.join(homedir(), 'Library', 'Caches', 'ms-playwright'),
    path.join(homedir(), '.cache', 'ms-playwright'),
  ]) {
    if (!existsSync(cache)) continue;
    const releases = readdirSync(cache).filter(name => /^chromium_headless_shell-\d+$/.test(name))
      .sort((a, b) => Number(b.split('-').pop()) - Number(a.split('-').pop()));
    for (const release of releases) {
      for (const platform of ['mac-arm64', 'mac-x64', 'linux64', 'linux-arm64']) {
        const executable = path.join(cache, release, 'chrome-headless-shell-' + platform, 'chrome-headless-shell');
        if (existsSync(executable)) return executable;
      }
    }
  }
  return null;
}

async function openChromium(t, executable) {
  const profile = mkdtempSync(path.join(root, '.visual-browser-'));
  const child = spawn(executable, [
    '--headless', '--no-sandbox', '--disable-background-networking', '--remote-debugging-pipe',
    '--user-data-dir=' + profile, '--window-size=1000,800', 'about:blank',
  ], { stdio: ['ignore', 'ignore', 'ignore', 'pipe', 'pipe'] });
  let next = 0;
  let buffer = '';
  const pending = new Map();
  const exited = new Promise(resolve => child.once('close', resolve));
  const abort = error => {
    for (const { reject } of pending.values()) reject(error);
    pending.clear();
  };
  child.once('error', abort);
  child.once('close', () => abort(new Error('Chromium closed')));
  child.stdio[3].on('error', abort);
  child.stdio[4].setEncoding('utf8');
  child.stdio[4].on('data', chunk => {
    const messages = (buffer + chunk).split('\0');
    buffer = messages.pop();
    for (const packet of messages) {
      const { id, error, result } = JSON.parse(packet);
      const request = pending.get(id);
      if (!request) continue;
      pending.delete(id);
      if (error) request.reject(new Error(error.message));
      else request.resolve(result);
    }
  });
  t.after(async () => {
    child.kill();
    await exited;
    rmSync(profile, { recursive: true, force: true });
  });

  function send(method, params = {}, sessionId) {
    return new Promise((resolve, reject) => {
      const id = ++next;
      const timer = setTimeout(() => {
        pending.delete(id);
        reject(new Error('Chromium timed out on ' + method));
      }, 4500);
      pending.set(id, {
        resolve: result => { clearTimeout(timer); resolve(result); },
        reject: error => { clearTimeout(timer); reject(error); },
      });
      child.stdio[3].write(JSON.stringify({ id, method, params, sessionId }) + '\0');
    });
  }
  const { targetId } = await send('Target.createTarget', { url: 'about:blank' });
  const { sessionId } = await send('Target.attachToTarget', { targetId, flatten: true });
  const command = (method, params) => send(method, params, sessionId);
  const run = async expression => {
    const { result, exceptionDetails } = await command('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
    if (exceptionDetails) throw new Error(exceptionDetails.exception?.description || exceptionDetails.text);
    return result.value;
  };
  async function waitFor(expression) {
    for (let attempt = 0; attempt < 80; attempt++) {
      if (await run(expression)) return;
      await delay(35);
    }
    assert.fail('Browser condition timed out: ' + expression);
  }
  async function click(x, y) {
    await command('Input.dispatchMouseEvent', { type: 'mousePressed', button: 'left', clickCount: 1, x, y });
    await command('Input.dispatchMouseEvent', { type: 'mouseReleased', button: 'left', clickCount: 1, x, y });
  }
  return { command, run, waitFor, click };
}

const browser = cachedChromium();
test('real opaque sandbox renders visual cards and prevents viewport feedback', { skip: !browser && 'No isolated Chromium binary' }, async t => {
  const { files: shellFiles } = await buildShell({ basePath: '/tower' });
  const launcher = shellFiles.get(visualLauncherName).toString();
  const sandboxMeta = shellFiles.get('index.html').toString().match(/<meta name="board-visual-sandbox" content="([^"]+)">/);
  const sandboxPath = sandboxMeta[1];
  const fallbackPath = '/tower/visual-sandbox.html';
  let sandboxRequests = 0;
  let fallbackRequests = 0;
  let denyHashedSandbox = false;
  const lightbox = file('web/src/index.html').match(/<div class="lightbox" .*?<\/div><\/div>(?=<div class="file-preview-modal")/)[0];
  const css = file('web/src/styles/ui-polish.css') + `
    [hidden]{display:none!important}.lightbox.is-visual{position:fixed;inset:0;padding-top:48px;background:white}
    .lightbox-visual{height:600px}.fixture-gap{height:1800px}`;
  const probes = [];
  const files = new Map([
    ['/visual/index.js', file('web/src/visual/index.js')], ['/visual/detect.js', file('web/src/visual/detect.js')],
    ['/net/direct.js', file('web/src/net/direct.js')], ['/markdown.js', file('web/src/legacy/markdown.js')],
    ['/overlays.js', file('web/src/legacy/overlays.js')], ['/overlay-bindings.js', file('web/src/legacy/overlay-bindings.js')],
    ['/marked.js', file('assets/vendor/marked.umd.js')], ['/purify.js', file('assets/vendor/purify.min.js')],
  ]);
  const server = createServer((request, response) => {
    const url = new URL(request.url, 'http://localhost');
    if (url.pathname.startsWith('/probe')) {
      probes.push(url.pathname);
      return response.writeHead(204).end();
    }
    if (files.has(url.pathname)) {
      return response.writeHead(200, { 'Content-Type': 'text/javascript' }).end(files.get(url.pathname));
    }
    if (url.pathname === '/fixture.css') {
      return response.writeHead(200, { 'Content-Type': 'text/css' }).end(css);
    }
    if (url.pathname === sandboxPath || url.pathname === fallbackPath) {
      if (url.pathname === sandboxPath) {
        sandboxRequests++;
        if (denyHashedSandbox) return response.writeHead(200, {
          'Content-Type': 'text/html',
          'X-Frame-Options': 'DENY',
          'Content-Security-Policy': "default-src 'none'; script-src 'self'; frame-ancestors 'none'",
        }).end(launcher);
      } else fallbackRequests++;
      return response.writeHead(200, {
        'Content-Type': 'text/html',
        'Content-Security-Policy': "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; frame-src 'none'; child-src 'none'; object-src 'none'; media-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'self'",
        'X-Frame-Options': 'SAMEORIGIN',
      }).end(launcher);
    }
    response.writeHead(200, { 'Content-Type': 'text/html', 'Content-Security-Policy': "style-src 'self'" }).end(`<!doctype html>
      <link rel="stylesheet" href="/fixture.css">
      ${sandboxMeta[0]}
      <section id="card"></section>${lightbox}
      <script src="/marked.js"></script><script src="/purify.js"></script>
      <script>const $=id=>document.getElementById(id), draft=true, uiText=(key,fallback)=>fallback;
      let copied='';const copyText=async text=>{copied=text;return true};
      const listeners=new Set(), add=window.addEventListener.bind(window), remove=window.removeEventListener.bind(window);
      window.addEventListener=(type,cb,opts)=>{if(type==='message')listeners.add(cb);add(type,cb,opts)};
      window.removeEventListener=(type,cb,opts)=>{if(type==='message')listeners.delete(cb);remove(type,cb,opts)};
      const events=[];add('message',event=>events.push({type:event.data?.type,height:event.data?.height,origin:event.origin}));</script>
      <script src="/markdown.js"></script><script src="/overlays.js"></script><script src="/overlay-bindings.js"></script>
      <script type="module">
      import {createVisualRenderer,prepareVisualHtmlDocument,sanitizeVisualSvg} from '/visual/index.js';
      window.Tatai={visual:createVisualRenderer({basePath:'/tower'})};
      window.createVisualRenderer=createVisualRenderer;
      window.prepare=prepareVisualHtmlDocument;window.sanitize=sanitizeVisualSvg;
      window.render=(lang,raw)=>{
        const card=$('card');const pre=document.createElement('pre');const code=document.createElement('code');
        code.className='language-'+lang;code.textContent=raw;pre.append(code);card.replaceChildren(pre);
        enhanceMarkdownCodeBlocks(card);
      };
      window.frameRect=selector=>{const {x,y}=document.querySelector(selector).getBoundingClientRect();return {x,y}};
      window.press=selector=>document.querySelector(selector).click();
      </script>`);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => {server.closeAllConnections();server.close();});

  const { command, run, waitFor, click } = await openChromium(t, browser);
  await command('Page.navigate', { url: `http://127.0.0.1:${server.address().port}/` });
  await waitFor('typeof render === "function"');

  const cleaning = `<!doctype html><html class="diagram"><head><base href="/probe-base"><meta http-equiv="r&#x65;fresh" content="0;url=/probe-refresh">
  <meta http-equiv="X-UA-Compatible" content="IE=edge"><meta http-equiv="Content-Type" content="text/html; charset=utf-8"></head><body class="plot">
  <template><template><BASE target="_top"><meta http-equiv="&#9;REFRESH&#x20;" content="0;url=/probe-template"></template></template>
  <meta name="viewport" content="width=device-width"><img src="/probe-parser"><iframe src="/probe-frame"></iframe></body></html>`;
  const prepared = await run(`prepare(${JSON.stringify(cleaning)},'</script><img>')`);
  assert.match(prepared, /^<!doctype html>\s*<html class="diagram"><head><meta http-equiv="Content-Security-Policy"/);
  assert.match(prepared, /connect-src 'none'/);
  const policy = markup => /http-equiv="Content-Security-Policy" content="([^"]+)"/.exec(markup)[1];
  assert.equal(policy(prepared), policy(launcher));
  assert.match(prepared, /<body class="plot">/);
  assert.match(prepared, /<meta http-equiv="X-UA-Compatible" content="IE=edge">/);
  assert.match(prepared, /<meta http-equiv="Content-Type" content="text\/html; charset=utf-8">/);
  assert.match(prepared, /<template><template><\/template><\/template>/);
  assert.doesNotMatch(prepared, /<base\b|http-equiv="\s*refresh|<\/script><img>/i);

  for (const source of ['', '<svg/>', '<svg><rect></svg>', '<html><rect/></html>', '<!DOCTYPE svg><svg><rect/></svg>']) {
    assert.deepEqual(await run(`sanitize(${JSON.stringify(source)})`), { ok: false });
  }
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 200 80">
    <defs><linearGradient id="paint"><stop offset="0" stop-color="red"/></linearGradient><rect id="node" width="30" height="30"/></defs>
    <style>.node { fill: url(#paint); stroke: red; background-image: url(https://example.invalid/image); }</style>
    <script/><iframe/><object/><embed/><foreignObject><div xmlns="http://www.w3.org/1999/xhtml">ignored</div></foreignObject>
    <rect class="node" xml:base="https://example.invalid/" onload="ignored" width="40" height="30" style="font-weight:bold;fill:url(https://example.invalid/fill)"/>
    <use xlink:href="#node"/><use href="https://example.invalid/remote#node"/><image href="data:image/png,ignored"/>
    </svg>`;
  const vector = await run(`sanitize(${JSON.stringify(svg)})`);
  assert.equal(vector.ok, true);
  assert.deepEqual([vector.width, vector.height], [200, 80]);
  for (const [attributes, dimensions] of [
    ['viewBox="-12 5 980 530" width="200" height="90px"', [980, 530]],
    ['viewBox="0, 0, 1.4e3, 500.5" width="100%" height="100%"', [1400, 500.5]],
    ['width="980" height="530px"', [980, 530]],
    ['viewBox="0 0 0 300" width="400px" height="300"', [400, 300]],
    ['width="100%" height="530px"', [undefined, undefined]],
    ['width="0" height="-20px"', [undefined, undefined]],
  ]) {
    const source = `<svg ${attributes}><rect/></svg>`;
    const result = await run(`sanitize(${JSON.stringify(source)})`);
    assert.equal(result.ok, true, source);
    assert.deepEqual([result.width, result.height], dimensions, source);
  }
  const decoded = decodeURIComponent(vector.dataUrl.split(',')[1]);
  assert.match(decoded, /href="#node"/);
  assert.equal((decoded.match(/<use\b/g) || []).length, 1);
  assert.match(decoded, /fill:url\(#paint\)/);
  assert.match(decoded, /font-weight:bold/);
  assert.doesNotMatch(decoded, /<script|<iframe|<object|<embed|<foreignObject|\bonload=|xml:base|example\.invalid|data:image/i);

  await run(`render('svg',${JSON.stringify(svg)})`);
  assert.match(await run("document.querySelector('.has-visual-preview img').src"), /^data:image\/svg\+xml[;,]/);
  await run(`render('svg', '<svg><rect></svg>')`);
  assert.equal(await run("!document.querySelector('.has-visual-preview') && !$('card').querySelector('pre').hidden"), true);

  const svgWithBareAmp = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 60" width="100%">
    <rect width="240" height="60" fill="#fff"/>
    <text x="12" y="34">Token & 时间 &amp; Cost</text>
  </svg>`;
  const ampRes = await run(`sanitize(${JSON.stringify(svgWithBareAmp)})`);
  assert.equal(ampRes.ok, true);
  assert.match(decodeURIComponent(ampRes.dataUrl.split(',')[1]), /width="240" height="60"|height="60" width="240"/);

  const unclosedSvgMarkdown = [
    '结论如下：',
    '',
    '```svg',
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 760 295" width="100%" style="max-width:760px;background:#fff;">',
    '  <rect x="20" y="20" width="720" height="255" rx="10" fill="#f8fafc"/>',
    '  <text x="36" y="60">Token & 耗时拆解</text>',
    '</svg>',
    '',
    '### 一句话概括根因',
    '',
    '- 协调与审查占比最高',
  ].join('\n');
  await run(`renderMarkdown($('card'),${JSON.stringify(unclosedSvgMarkdown)})`);
  await waitFor("document.querySelector('#card .has-visual-preview img')?.complete");
  assert.deepEqual(await run(`(() => {
    const img = document.querySelector('#card .has-visual-preview img');
    const h3 = document.querySelector('#card h3');
    return [Boolean(img && img.src.startsWith('data:image/svg+xml')), img?.naturalWidth, img?.naturalHeight, h3?.textContent];
  })()`), [true, 760, 295, '一句话概括根因']);

  const markdown = [
    '<script>window.nonFencedScript = true</script>',
    '<svg><rect width="20" height="20"></rect></svg>',
    '',
    '```html',
    '<div style="color:red">Keep this sample</div>',
    '```',
  ].join('\n');
  await run(`renderMarkdown($('card'),${JSON.stringify(markdown)})`);
  assert.equal(await run("!window.nonFencedScript && !$('card').querySelector('script, svg, iframe')"), true);
  assert.match(await run("$('card').querySelector('pre').textContent"), /^<div style=/);

  for (const dispatch of ['update()', 'requestAnimationFrame(update)', 'setTimeout(update, 25)']) {
    const loop = '<style>body{margin:0}</style><div id="plot" style="height:300px"></div>' +
      '<script>const update=()=>plot.style.height=(innerHeight===300?500:300)+"px";addEventListener("resize",()=>{' +
      dispatch + '});</script>';
    await run(`events.length=0;render('html-visual',${JSON.stringify(loop)})`);
    await waitFor("document.querySelector('#card iframe')?.height === '500'");
    await delay(150);
    assert.deepEqual(await run("events.filter(event=>event.type==='tower-visual-height').map(event=>event.height)"), [300, 500], dispatch);
  }

  await run(`events.length=0;render('html-visual','<style>body{margin:0}.plot{height:100vh}.footer{height:40px}</style><div class="plot"></div><div class="footer"></div>')`);
  await waitFor("document.querySelector('#card iframe')?.height === '260'");
  await delay(150);
  assert.deepEqual(await run("events.filter(event=>event.type==='tower-visual-height').map(event=>event.height)"), [260]);

  const interactive = `<style>body{margin:0}label{display:block;height:32px}.plot{height:268px}body:has(#expand:checked) .plot{height:468px}</style>
    <label><input type="checkbox" id="expand"> Expand</label><div class="plot">Graph</div>
    <img hidden src="/probe-card"><iframe hidden src="/probe-nested"></iframe>`;
  await run(`events.length=0;render('html-visual',${JSON.stringify(interactive)})`);
  await waitFor("document.querySelector('#card iframe')?.height === '300'");
  assert.deepEqual(await run(`(() => {
    const frame=document.querySelector('#card iframe');
    return [frame.getAttribute('sandbox'),frame.referrerPolicy,frame.src.includes('${sandboxPath}#'),
      frame.contentDocument===null,events.some(event=>event.type==='tower-visual-ready'&&event.origin==='null')];
  })()`), ['allow-scripts', 'no-referrer', true, true, true]);

  const { x, y } = await run("frameRect('#card iframe')");
  await click(x + 10, y + 10);
  await waitFor("document.querySelector('#card iframe')?.height === '500'");
  await click(x + 10, y + 10);
  await waitFor("document.querySelector('#card iframe')?.height === '300'");
  assert.deepEqual(await run("events.filter(event=>event.type==='tower-visual-height').map(event=>event.height)"), [300, 500, 300]);

  await run("press('.mermaid-view-btn:nth-child(2)')");
  assert.equal(await run("!document.querySelector('#card pre').hidden && document.querySelector('.visual-html-stage').hidden"), true);
  await run("press('.code-copy-btn')");
  assert.equal(await run('copied'), interactive);
  await run("press('.mermaid-view-btn:first-child');press('.mermaid-zoom-btn')");
  await waitFor("events.filter(event=>event.type==='tower-visual-ready').length === 2 && !$('lightbox').hidden");
  assert.equal(await run("$('lightbox-visual').querySelector('iframe').getBoundingClientRect().height"), 600);
  await run(`(() => {
    const frame=document.querySelector('#lightbox iframe');
    frame.contentWindow.postMessage({type:'tower-visual-render',id:frame.src.split('#')[1],
      html:'<script>parent.postMessage({type:"unexpected-second-render"},"*")</script>'},'*');
  })()`);
  assert.equal(await run("$('lightbox').classList.contains('is-visual') && $('lightbox-image').hidden && listeners.size===1"), true);
  const full = await run("frameRect('#lightbox-visual iframe')");
  await click(full.x + 10, full.y + 10);
  await command('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 });
  await waitFor("$('lightbox').hidden && !document.querySelector('#lightbox iframe')");
  assert.equal(await run("events.some(event=>event.type==='tower-visual-escape'&&event.origin==='null')"), true);
  assert.equal(await run("events.some(event=>event.type==='unexpected-second-render')"), false);
  await run("press('.mermaid-zoom-btn');press('#lightbox-close');$('card').replaceChildren()");
  await waitFor('listeners.size===0');

  await run(`events.length=0;render('html-visual',${JSON.stringify(interactive)})`);
  await waitFor("document.querySelector('#card iframe')?.height === '300'");
  await run("window.cachedCard=$('card').firstElementChild;window.firstFrameUrl=$('card').querySelector('iframe').src;cachedCard.remove()");
  await waitFor('listeners.size===0');
  await run("$('card').append(cachedCard)");
  await waitFor("document.querySelector('#card iframe')?.height === '300'");
  assert.equal(await run("$('card').querySelector('iframe').src !== firstFrameUrl"), true);
  await run("Tatai.visual.dispose()");
  assert.equal(await run("listeners.size===0 && !document.querySelector('#card iframe')"), true);

  const requestsBeforeScrolling = sandboxRequests;
  await run(`(() => {
    const first = document.createElement('section');
    const gap = document.createElement('div');
    gap.className = 'fixture-gap';
    const second = document.createElement('section');
    first.id = 'first-visual';
    second.id = 'second-visual';
    $('card').replaceChildren(first, gap, second);
    window.scrollTo(0, 0);
    window.pool = createVisualRenderer({ maxActiveChatFrames: 1 });
    pool.mountHtml(first, ${JSON.stringify(interactive)});
    pool.mountHtml(second, ${JSON.stringify(interactive)});
  })()`);
  await waitFor("$('first-visual').querySelector('iframe')?.height === '300'");
  assert.equal(await run("$('second-visual').querySelector('tower-visual-host').getBoundingClientRect().height"), 220);
  assert.equal(await run("$('second-visual').querySelector('iframe') === null"), true);
  assert.equal(sandboxRequests - requestsBeforeScrolling, 1);

  await run("window.firstPoolFrame = $('first-visual').querySelector('iframe').src; $('second-visual').scrollIntoView()");
  await waitFor("$('second-visual').querySelector('iframe')?.height === '300' && !$('first-visual').querySelector('iframe')");
  assert.equal(await run("$('first-visual').querySelector('tower-visual-host').getBoundingClientRect().height"), 300);
  await run("window.scrollTo(0, 0)");
  await waitFor("$('first-visual').querySelector('iframe')?.height === '300' && !$('second-visual').querySelector('iframe')");
  assert.equal(await run("$('first-visual').querySelector('iframe').src !== firstPoolFrame"), true);
  await run('pool.dispose()');
  assert.equal(await run("listeners.size === 0 && !$('card').querySelector('iframe')"), true);
  assert.deepEqual(probes, [], 'preparing and rendering cannot request remote resources');

  denyHashedSandbox = true;
  const requestsBeforeDenial = sandboxRequests;
  const fallbackDocument = '<!DOCTYPE html><html><head><style>body{margin:0} main{height:386px}</style></head><body><main>2027 年规划</main></body></html>';
  await run(`events.length=0;Tatai.visual=createVisualRenderer();render('html-visual',${JSON.stringify(fallbackDocument)})`);
  await waitFor("document.querySelector('#card iframe')?.height === '386'");
  assert.equal(sandboxRequests - requestsBeforeDenial, 1);
  assert.equal(fallbackRequests, 1);
  assert.deepEqual(await run(`(() => {
    const frame=$('card').querySelector('iframe');
    return [new URL(frame.src).pathname,frame.contentDocument===null,
      events.filter(event=>event.type==='tower-visual-ready'&&event.origin==='null').length,
      $('card').textContent.includes('交互图加载失败'),$('card').querySelector('pre').hidden];
  })()`), [fallbackPath, true, 1, false, true]);
  await run('Tatai.visual.dispose()');
  assert.equal(await run("listeners.size === 0 && !$('card').querySelector('iframe')"), true);
  t.diagnostic('Blocked hashed sandbox fell back to /tower/visual-sandbox.html and reported 386px from an opaque frame.');
});
