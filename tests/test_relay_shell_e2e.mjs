// Full-chain automated browser-shell E2E matrix (M3-4):
// Builds the real strict-CSP relay web shell (`web/build.mjs --shell`) into a temporary directory, serves it
// alongside `/v1/agent` and `/v1/client` from a single-origin HTTP+WS gateway connected to the real Python
// Board + Handler (`auth.enforce=True`, ApprovalStore, PermissionSettings, RelayService with
// `legacy_forwarding_headers=False`), fetches the shell assets over HTTP verifying strict CSP + SRI +
// SHA256SUMS, and executes the real built `assets/shell-<hash>.js` bundle in an isolated VM context backed by
// real Node WebCrypto (`crypto.subtle`, non-extractable P-256 keys), real `WebSocket`, and realm-aware
// in-memory `IndexedDB`.
//
// Runs 100% self-contained in normal `make test` via the built-in loopback relay, AND additionally runs the
// entire browser-shell E2E through the real private `TataiRelay` server whenever `TATAI_RELAY_REPO` is set.

import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createInterface } from 'node:readline';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const require = createRequire(import.meta.url);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const { writeShell } = await import('../web/build.mjs');

const CLEAN_ENV = Object.fromEntries(Object.entries(process.env).filter(([name]) => ![
  'SESSION_BOARD_CLI_RUNNER', 'SESSION_BOARD_ROOT_SESSION', 'BOARD_DATA_DIR', 'BOARD_PORT', 'PLUGIN_DATA',
  'CLAUDECODE', 'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_EFFORT',
].includes(name)));

function findPython() {
  for (const candidate of [process.env.TATAI_TEST_PYTHON, path.join(ROOT, '.venv/bin/python')].filter(Boolean)) {
    if (
      fs.existsSync(candidate)
      && spawnSync(candidate, ['-c', 'import cryptography, websockets'], { env: CLEAN_ENV }).status === 0
    ) {
      return candidate;
    }
  }
  return null;
}

let hasEsbuild = true;
try { require.resolve('esbuild'); } catch { hasEsbuild = false; }

const PYTHON = findPython();
const HAS_WS = typeof globalThis.WebSocket === 'function';
const SKIP_BASE = !hasEsbuild
  ? 'esbuild is not installed (run `make web-deps`)'
  : !PYTHON
    ? 'Python with cryptography & websockets not found (run `make venv`)'
    : !HAS_WS
      ? 'Node 22+ global WebSocket is required'
      : false;

const RELAY_REPO = process.env.TATAI_RELAY_REPO || '';
const SKIP_REAL_RELAY = SKIP_BASE
  || (!RELAY_REPO ? 'TATAI_RELAY_REPO is not set'
    : !fs.existsSync(path.join(RELAY_REPO, 'tatai_relay', '__main__.py'))
      ? `TATAI_RELAY_REPO=${RELAY_REPO} is not a TataiRelay checkout`
      : false);

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function until(predicate, what = 'condition', timeout = 15000) {
  const deadline = Date.now() + timeout;
  while (!(await predicate())) {
    if (Date.now() > deadline) throw new Error(`timed out waiting for ${what}`);
    await sleep(15);
  }
}

// ----- Python real Board + RelayService + ShellRelayGateway bridge -----------------------------------------

class BackendBridge {
  constructor(proc) {
    this.proc = proc;
    this.nextId = 1;
    this.waiters = new Map();
    this.stderr = '';
    this.ready = null;
    proc.stderr.on('data', (chunk) => { this.stderr += chunk.toString('utf8'); });
    createInterface({ input: proc.stdout }).on('line', (line) => {
      let msg;
      try { msg = JSON.parse(line); } catch { return; }
      if (msg.op === 'ready' || msg.op === 'unavailable') {
        this._readyResolve?.(msg);
        return;
      }
      const waiter = this.waiters.get(msg.id);
      if (waiter) {
        this.waiters.delete(msg.id);
        waiter.resolve(msg);
      }
    });
  }

  static async start({ shellDir, realRelay = false }) {
    const args = ['-u', path.join(ROOT, 'tests', 'test_remote_e2e.py'), '--bridge', '--shell-dir', shellDir];
    if (realRelay) args.push('--real-relay');
    const proc = spawn(PYTHON, args, { cwd: ROOT, env: CLEAN_ENV, stdio: ['pipe', 'pipe', 'pipe'] });
    const bridge = new BackendBridge(proc);
    const first = await new Promise((resolve, reject) => {
      bridge._readyResolve = resolve;
      const timer = setTimeout(() => reject(new Error(`bridge timed out starting:\n${bridge.stderr}`)), 30000);
      proc.once('exit', (code) => {
        clearTimeout(timer);
        reject(new Error(`bridge exited early (${code}):\n${bridge.stderr}`));
      });
      bridge._readyResolve = (m) => { clearTimeout(timer); resolve(m); };
    });
    if (first.op !== 'ready') throw new Error(`bridge unavailable: ${first.reason}`);
    bridge.info = first;
    return bridge;
  }

  async cmd(name, extra = {}, timeout = 20000) {
    const id = this.nextId++;
    const reply = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.waiters.delete(id);
        reject(new Error(`bridge cmd '${name}' timed out:\n${this.stderr}`));
      }, timeout);
      this.waiters.set(id, { resolve: (m) => { clearTimeout(timer); resolve(m); } });
      this.proc.stdin.write(`${JSON.stringify({ id, cmd: name, ...extra })}\n`);
    });
    if (!reply.ok) throw new Error(`bridge cmd '${name}' failed: ${reply.error}`);
    return reply;
  }

  // Real HTTP call to the local Board server using the bootstrapped HttpOnly Cookie + Origin.
  async localHttp(method, urlPath, body = null, { write = false } = {}) {
    const headers = { Cookie: this.info.cookie };
    if (write) headers.Origin = this.info.origin;
    let payload;
    if (body !== null) {
      headers['Content-Type'] = 'application/json';
      payload = JSON.stringify(body);
    }
    const res = await fetch(`${this.info.board_url}${urlPath}`, { method, headers, body: payload });
    const text = await res.text();
    const ct = res.headers.get('content-type') || '';
    const data = ct.includes('application/json') && text ? JSON.parse(text) : text;
    return { status: res.status, data };
  }

  async stop() {
    try { await this.cmd('quit', {}, 5000); } catch { /* exiting */ }
    try { this.proc.stdin.end(); } catch { /* closed */ }
    await new Promise((resolve) => {
      if (this.proc.exitCode !== null) return resolve();
      const timer = setTimeout(() => { try { this.proc.kill('SIGKILL'); } catch {} resolve(); }, 5000);
      this.proc.once('exit', () => { clearTimeout(timer); resolve(); });
    });
  }
}

// ----- In-memory realm-aware IndexedDB & lightweight DOM for the real built shell bundle -------------------

class SharedIndexedDB {
  #stores = new Map();

  #table(name) {
    if (!this.#stores.has(name)) this.#stores.set(name, new Map());
    return this.#stores.get(name);
  }

  rawGet(agentId) {
    return this.#table('pairings').get(agentId) ?? null;
  }

  rawList() {
    return [...this.#table('pairings').values()];
  }

  rawPut(record) {
    this.#table('pairings').set(record.agentId, this.#cloneToHost(record));
  }

  #cloneToHost(record) {
    if (!record || typeof record !== 'object') return record;
    const out = {};
    for (const [k, v] of Object.entries(record)) {
      if (v && ArrayBuffer.isView(v)) out[k] = new Uint8Array(v.buffer.slice(v.byteOffset, v.byteOffset + v.byteLength));
      else out[k] = v; // preserves opaque CryptoKey handles
    }
    return out;
  }

  #cloneForRealm(record, Uint8ArrayCtor) {
    if (!record || typeof record !== 'object') return record;
    const out = {};
    for (const [k, v] of Object.entries(record)) {
      if (v instanceof Uint8Array) out[k] = new Uint8ArrayCtor(v);
      else out[k] = v;
    }
    return out;
  }

  // Returns a standards-shaped `indexedDB` facade whose reads return Uint8Array instances belonging to `realm`.
  forContext(getUint8ArrayCtor) {
    const backing = this;
    return {
      open(dbName, _version) {
        const req = { result: null, error: null, onupgradeneeded: null, onsuccess: null, onerror: null };
        queueMicrotask(() => {
          const objectStoreNames = { contains: (n) => backing.#stores.has(n) };
          const db = {
            name: dbName,
            objectStoreNames,
            onversionchange: null,
            close() {},
            createObjectStore(storeName) {
              backing.#table(storeName);
              return {};
            },
            transaction(storeName) {
              const table = backing.#table(storeName);
              const tx = { oncomplete: null, onerror: null, onabort: null };
              const finish = (opReq, fn) => {
                queueMicrotask(() => {
                  try {
                    opReq.result = fn();
                    opReq.onsuccess?.({ target: opReq });
                    setTimeout(() => { tx.oncomplete?.({ target: tx }); }, 0);
                  } catch (err) {
                    opReq.error = err;
                    opReq.onerror?.({ target: opReq });
                    tx.error = err;
                    setTimeout(() => { tx.onerror?.({ target: tx }); }, 0);
                  }
                });
                return opReq;
              };
              tx.objectStore = () => ({
                get(key) {
                  const opReq = { result: undefined, error: null, onsuccess: null, onerror: null };
                  return finish(opReq, () => {
                    const hit = table.get(key);
                    return hit ? backing.#cloneForRealm(hit, getUint8ArrayCtor()) : undefined;
                  });
                },
                put(value) {
                  const opReq = { result: undefined, error: null, onsuccess: null, onerror: null };
                  return finish(opReq, () => {
                    table.set(value.agentId, backing.#cloneToHost(value));
                    return value.agentId;
                  });
                },
                delete(key) {
                  const opReq = { result: undefined, error: null, onsuccess: null, onerror: null };
                  return finish(opReq, () => {
                    table.delete(key);
                    return undefined;
                  });
                },
                getAll() {
                  const opReq = { result: undefined, error: null, onsuccess: null, onerror: null };
                  return finish(opReq, () => [...table.values()].map((r) => backing.#cloneForRealm(r, getUint8ArrayCtor())));
                },
              });
              return tx;
            },
          };
          req.result = db;
          if (!objectStoreNames.contains('pairings')) req.onupgradeneeded?.({ target: req });
          req.onsuccess?.({ target: req });
        });
        return req;
      },
    };
  }
}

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
    this._classes = new Set();
    this.classList = {
      add: (c) => this._classes.add(c),
      remove: (c) => this._classes.delete(c),
      contains: (c) => this._classes.has(c),
    };
  }
  set className(v) {
    this._classes.clear();
    for (const c of String(v).split(/\s+/).filter(Boolean)) this._classes.add(c);
    this._cls = String(v);
  }
  get className() { return this._cls ?? ''; }
  set id(v) { this.attributes.set('id', String(v)); }
  get id() { return this.attributes.get('id'); }
  set href(v) { this.attributes.set('href', String(v)); }
  get href() { return this.attributes.get('href') ?? ''; }
  set src(v) { this.attributes.set('src', String(v)); }
  get src() { return this.attributes.get('src') ?? ''; }
  set rel(v) { this.attributes.set('rel', String(v)); }
  get rel() { return this.attributes.get('rel') ?? ''; }
  set type(v) { this.attributes.set('type', String(v)); }
  get type() { return this.attributes.get('type') ?? ''; }
  setAttribute(n, v) { this.attributes.set(n, String(v)); }
  getAttribute(n) { return this.attributes.get(n) ?? null; }
  removeAttribute(n) { this.attributes.delete(n); }
  addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); }
  click() {
    for (const fn of [...(this.listeners.click ?? [])]) fn({ target: this, preventDefault() {}, stopPropagation() {} });
  }
  #adopt(nodes) {
    for (const n of nodes) {
      if (n.parent) n.parent.children.splice(n.parent.children.indexOf(n), 1);
      n.parent = this;
    }
    return nodes;
  }
  append(...nodes) { this.children.push(...this.#adopt(nodes)); }
  prepend(...nodes) { this.children.unshift(...this.#adopt(nodes)); }
  replaceChildren(...nodes) {
    for (const c of this.children) c.parent = null;
    this.children = [];
    this.append(...nodes);
  }
  after(node) {
    const p = this.parent;
    p.#adopt([node]);
    p.children.splice(p.children.indexOf(this) + 1, 0, node);
    node.parent = p;
  }
  replaceWith(node) {
    if (!this.parent) return;
    const parent = this.parent;
    parent.#adopt([node]);
    parent.children.splice(parent.children.indexOf(this), 1, node);
    this.parent = null;
  }
  remove() {
    if (this.parent) {
      this.parent.children.splice(this.parent.children.indexOf(this), 1);
      this.parent = null;
    }
  }
  set textContent(v) { this.children = []; this.textValue = String(v); }
  get textContent() { return this.textValue + this.children.map((c) => c.textContent).join(''); }
  *walk() { yield this; for (const c of this.children) yield* c.walk(); }
}

class FakeText {
  constructor(t) { this.textContent = String(t); this.parent = null; }
  *walk() { yield this; }
}

// Fetch index.html + strict CSP + SRI + SHA256SUMS from the real HTTP gateway, and return the real shell JS.
async function fetchAndVerifyShellFromGateway(gatewayUrl, expectedCsp) {
  for (const pagePath of ['/', '/pair']) {
    const res = await fetch(`${gatewayUrl}${pagePath}`);
    assert.equal(res.status, 200, pagePath);
    const csp = res.headers.get('content-security-policy');
    assert.equal(csp, expectedCsp, `${pagePath}: strict CSP header matches csp.txt`);
    assert.match(csp, /default-src 'none'/);
    assert.match(csp, /script-src 'self'/);
    assert.match(csp, /style-src 'self'/);
    assert.match(csp, /object-src 'none'/);
    assert.match(csp, /frame-ancestors 'none'/);
    assert.doesNotMatch(csp, /unsafe-inline|unsafe-eval/);
    assert.equal(res.headers.get('x-content-type-options'), 'nosniff');
    assert.equal(res.headers.get('referrer-policy'), 'no-referrer');
  }

  const indexHtml = await (await fetch(`${gatewayUrl}/`)).text();
  const scripts = [...indexHtml.matchAll(/<script\s+src="\/([^"]+)"\s+integrity="sha256-([^"]+)">\s*<\/script>/g)];
  const sheets = [...indexHtml.matchAll(/<link\s+rel="stylesheet"\s+href="\/([^"]+)"\s+integrity="sha256-([^"]+)">/g)];
  assert.equal(scripts.length, 4, 'marked, purify, shell, board');
  assert.equal(sheets.length, 1, 'board+shell stylesheet');

  let shellJs = null;
  for (const [, assetPath, expectedSri] of [...scripts, ...sheets]) {
    const res = await fetch(`${gatewayUrl}/${assetPath}`);
    assert.equal(res.status, 200, assetPath);
    assert.equal(res.headers.get('content-security-policy'), expectedCsp);
    const buf = Buffer.from(await res.arrayBuffer());
    const actualSri = createHash('sha256').update(buf).digest('base64');
    assert.equal(actualSri, expectedSri, `SRI matches for ${assetPath}`);
    if (/^assets\/shell-[0-9a-f]+\.js$/.test(assetPath)) shellJs = buf.toString('utf8');
  }
  assert.ok(shellJs, 'shell bundle JS fetched and SRI-verified');

  const sumsText = await (await fetch(`${gatewayUrl}/SHA256SUMS`)).text();
  const entries = sumsText.trim().split('\n').filter(Boolean);
  assert.ok(entries.length >= 6);
  for (const line of entries) {
    const [expectedHex, relPath] = line.split('  ');
    const res = await fetch(`${gatewayUrl}/${relPath}`);
    assert.equal(res.status, 200, relPath);
    const buf = Buffer.from(await res.arrayBuffer());
    assert.equal(createHash('sha256').update(buf).digest('hex'), expectedHex, `SHA256SUMS match for ${relPath}`);
  }
  return shellJs;
}

// Execute the real built `shell-<hash>.js` inside a browser-like VM context with real WebCrypto & WebSocket.
function launchShellPage({ url, shellJs, idb, localStorageMap }) {
  const parsed = new URL(url);
  const doc = {
    visibilityState: 'visible',
    listeners: {},
    createElement: (tag) => new FakeElement(doc, tag),
    createTextNode: (t) => new FakeText(t),
    addEventListener(type, fn) { (this.listeners[type] ??= []).push(fn); },
    getElementById: (id) => [...doc.documentElement.walk()].find((e) => e instanceof FakeElement && e.id === id) ?? null,
    querySelector: (sel) => {
      if (sel === '.brand .counts') return counts;
      if (sel === 'section.detail') return detail;
      if (sel.startsWith('#')) return doc.getElementById(sel.slice(1));
      if (sel.startsWith('.')) {
        const cls = sel.slice(1);
        return [...doc.documentElement.walk()].find((e) => e instanceof FakeElement && e.classList.contains(cls)) ?? null;
      }
      return null;
    },
    querySelectorAll: (sel) => {
      if (sel.includes('blob:')) {
        return [...doc.documentElement.walk()].filter((e) => e instanceof FakeElement
          && (e.getAttribute('src')?.startsWith('blob:') || e.getAttribute('href')?.startsWith('blob:')));
      }
      return [];
    },
  };
  doc.documentElement = new FakeElement(doc, 'html');
  doc.head = new FakeElement(doc, 'head');
  doc.body = new FakeElement(doc, 'body');
  doc.documentElement.append(doc.head, doc.body);
  const brand = new FakeElement(doc, 'div');
  const counts = new FakeElement(doc, 'div');
  const computerSlot = new FakeElement(doc, 'div');
  computerSlot.id = 'computer-switcher-slot';
  const detail = new FakeElement(doc, 'section');
  detail.className = 'detail';
  brand.append(counts);
  doc.body.append(brand, computerSlot, detail);

  const replaced = [];
  const location = {
    pathname: parsed.pathname,
    hash: parsed.hash,
    protocol: parsed.protocol,
    host: parsed.host,
    search: parsed.search,
    replace(next) { replaced.push(`replace:${next}`); },
    reload() { replaced.push('reload'); },
  };
  const timers = new Set();
  const intervals = new Set();
  const trackedSetTimeout = (fn, ms, ...args) => {
    const id = setTimeout(() => { timers.delete(id); fn(...args); }, ms);
    timers.add(id);
    return id;
  };
  const trackedClearTimeout = (id) => { timers.delete(id); clearTimeout(id); };
  const trackedSetInterval = (fn, ms, ...args) => {
    const id = setInterval(fn, ms, ...args);
    intervals.add(id);
    return id;
  };
  const trackedClearInterval = (id) => { intervals.delete(id); clearInterval(id); };

  const wsUrls = [];
  class TrackedWebSocket extends globalThis.WebSocket {
    constructor(wsUrl, ...rest) {
      wsUrls.push(String(wsUrl));
      super(wsUrl, ...rest);
    }
  }

  const createdBlobs = new Map();
  const revokedBlobs = [];
  const URLWrapper = class extends globalThis.URL {};
  URLWrapper.createObjectURL = (blob) => {
    const u = globalThis.URL.createObjectURL(blob);
    createdBlobs.set(u, blob);
    return u;
  };
  URLWrapper.revokeObjectURL = (u) => {
    revokedBlobs.push(u);
    createdBlobs.delete(u);
    globalThis.URL.revokeObjectURL(u);
  };

  let RealmUint8Array = Uint8Array;
  const indexedDB = idb.forContext(() => RealmUint8Array);
  const localStorage = {
    getItem: (k) => (localStorageMap.has(k) ? localStorageMap.get(k) : null),
    setItem: (k, v) => { localStorageMap.set(k, String(v)); },
    removeItem: (k) => { localStorageMap.delete(k); },
  };

  const context = {
    document: doc,
    location,
    navigator: {
      userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) Mobile/15E148 MicroMessenger/8.0.50',
      maxTouchPoints: 5,
      storage: { persist: async () => true },
    },
    history: {
      state: null,
      replaceState(_state, _title, next) {
        replaced.push(next);
        location.hash = '';
        location.pathname = next;
      },
    },
    localStorage,
    indexedDB,
    WebSocket: TrackedWebSocket,
    addEventListener() {},
    confirm: () => true,
    setTimeout: trackedSetTimeout,
    clearTimeout: trackedClearTimeout,
    setInterval: trackedSetInterval,
    clearInterval: trackedClearInterval,
    queueMicrotask,
    crypto: globalThis.crypto,
    CryptoKey: globalThis.CryptoKey,
    TextEncoder,
    TextDecoder,
    URL: URLWrapper,
    Blob: globalThis.Blob,
    DOMException: globalThis.DOMException,
    Event: globalThis.Event,
    MessageEvent: globalThis.MessageEvent,
    AbortController: globalThis.AbortController,
    Headers: globalThis.Headers,
    console,
  };
  context.globalThis = context;
  vm.createContext(context);
  RealmUint8Array = vm.runInContext('Uint8Array', context);
  vm.runInContext(shellJs, context);

  const allText = () => [...doc.documentElement.walk()]
    .map((n) => (n instanceof FakeText ? n.textContent : n.textValue))
    .filter(Boolean);
  const findButton = (label) => [...doc.documentElement.walk()]
    .find((e) => e instanceof FakeElement && e.tagName === 'BUTTON' && e.textContent === label) ?? null;

  return {
    context,
    doc,
    location,
    replaced,
    wsUrls,
    createdBlobs,
    revokedBlobs,
    allText,
    findButton,
    dispose() {
      try { context.Tatai?.relay?.connection?.stop(); } catch {}
      try { context.Tatai?.net?.transport?.dispose?.(); } catch {}
      for (const id of [...timers]) clearTimeout(id);
      for (const id of [...intervals]) clearInterval(id);
      timers.clear();
      intervals.clear();
    },
  };
}

// ----- Shared full 7-step browser-shell E2E matrix runner --------------------------------------------------

async function runFullShellMatrix(t, { realRelay }) {
  const tmpShellDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tatai-shell-e2e-'));
  t.after(() => fs.rmSync(tmpShellDir, { recursive: true, force: true }));
  await writeShell(tmpShellDir);

  const bridge = await BackendBridge.start({ shellDir: tmpShellDir, realRelay });
  t.after(() => bridge.stop());

  const { info } = bridge;
  const SID = info.session_id;
  const PNG = new Uint8Array(Buffer.from(info.png_b64, 'base64'));
  const idb = new SharedIndexedDB();
  const localStorageMap = new Map();

  // 0. Verify strict CSP, SRI and SHA256SUMS served by the same-origin gateway, and fetch real shell-<hash>.js.
  const shellJs = await fetchAndVerifyShellFromGateway(info.gateway_url, info.csp_header);

  // 1. Local Board creates a QR pairing link -> open /pair#v=1&a=...&s=... in the real shell bundle.
  const created = await bridge.localHttp('POST', '/api/remote/pairing', {}, { write: true });
  assert.equal(created.status, 200, JSON.stringify(created.data));
  const pairingUrl = created.data.pairing_url;
  assert.ok(pairingUrl.startsWith(`${info.gateway_url}/pair#v=1&a=`), pairingUrl);
  const pairingSecret = new URL(pairingUrl).hash.match(/s=([A-Za-z0-9_-]+)/)[1];

  const page = launchShellPage({ url: pairingUrl, shellJs, idb, localStorageMap });
  t.after(() => page.dispose());

  // Fragment MUST be erased at once via history.replaceState before any network call.
  assert.deepEqual(page.replaced, ['/pair'], 'pairing secret scrubbed from URL immediately');
  assert.equal(page.location.hash, '');
  await until(() => page.allText().includes('配对这个浏览器'), 'pairing intro screen');
  assert.deepEqual(page.wsUrls, [], 'no WebSocket opened before user starts pairing');

  // 2. Start pairing in DOM -> 6-digit SAS code on phone matches computer's GET /api/remote/pairing/requests.
  const nameInput = page.doc.getElementById('tatai-device-name');
  assert.ok(nameInput, 'device name input rendered');
  nameInput.value = '自动化 E2E iPhone';
  const startBtn = page.findButton('开始配对');
  assert.ok(startBtn, 'start pairing button rendered');
  startBtn.click();

  await until(() => page.doc.querySelector('.tatai-code') !== null, '6-digit SAS verification code in DOM');
  const phoneCode = page.doc.querySelector('.tatai-code').textContent;
  assert.match(phoneCode, /^\d{3} \d{3}$/);

  const reqRes = await bridge.localHttp('GET', '/api/remote/pairing/requests');
  assert.equal(reqRes.status, 200);
  assert.equal(reqRes.data.requests.length, 1);
  const pendingReq = reqRes.data.requests[0];
  assert.equal(pendingReq.verification_code, phoneCode, '6-digit SAS code matches digit-for-digit');
  assert.equal(pendingReq.device_name, '自动化 E2E iPhone');

  // 3. Computer confirms pairing -> non-extractable P-256 key saved in IndexedDB -> encrypted session connects.
  const confirmRes = await bridge.localHttp(
    'POST',
    `/api/remote/pairing/requests/${pendingReq.attempt_id}/confirm`,
    {},
    { write: true },
  );
  assert.equal(confirmRes.status, 200);
  assert.equal(confirmRes.data.confirmed, true);

  await until(() => page.allText().includes('配对成功'), 'pairing success screen');
  const savedRecords = idb.rawList();
  assert.equal(savedRecords.length, 1);
  const savedRecord = savedRecords[0];
  assert.ok(savedRecord.devicePrivateKey instanceof CryptoKey, 'stored devicePrivateKey is a CryptoKey');
  assert.equal(savedRecord.devicePrivateKey.extractable, false, 'devicePrivateKey MUST be non-extractable');
  assert.equal(savedRecord.devicePrivateKey.algorithm.namedCurve, 'P-256');
  await assert.rejects(crypto.subtle.exportKey('pkcs8', savedRecord.devicePrivateKey), 'non-extractable key cannot be exported (pkcs8)');
  await assert.rejects(crypto.subtle.exportKey('jwk', savedRecord.devicePrivateKey), 'non-extractable key cannot be exported (jwk)');

  // Enter board (triggers enterBoard -> status bar + favicon + forward-secret handshake).
  const enterBtn = page.findButton('进入看板');
  assert.ok(enterBtn, 'enter board button rendered');
  enterBtn.click();

  const conn = page.context.Tatai.relay.connection;
  const net = page.context.Tatai.net;
  await until(() => conn.status.state === 'connected', 'forward-secret encrypted connection');
  assert.equal(page.location.pathname, '/');
  assert.equal(conn.status.agentOnline, true);
  assert.equal(conn.status.agentName, '塔台联调机');
  await until(() => page.doc.querySelector('.tatai-relay-line')?.textContent === '经中继连接 · 塔台联调机 · 已连接', 'status bar text');
  // shell.js mounts the Tower SVG favicon immediately on boot (mountTowerFavicon).
  await until(() => [...page.doc.head.walk()].some((e) => e.tagName === 'LINK' && e.getAttribute('href')?.startsWith('data:image/svg+xml')), 'Tower SVG favicon');

  // 4. Full board operations via real `Tatai.net` over the encrypted channel.
  const sessionsRes = await net.request('/api/sessions');
  assert.equal(sessionsRes.status, 200);
  const sessionsJson = await sessionsRes.json();
  assert.equal(sessionsJson.sessions.length, 1);
  assert.equal(sessionsJson.sessions[0].title, info.secrets.title);
  assert.equal(sessionsJson.sessions[0].pinned, false);
  assert.equal('resume_command' in sessionsJson.sessions[0], false, 'remote session omits local resume_command');

  const knownComputer = {agent_id: 'test-mini', slug: 'jingang', alias: 'mac_mini'};
  const quickLinks = [{id: 'docs', label: 'Docs', url: 'https://example.com/docs'}];
  const preferencesRes = await net.request('/api/ui-preferences', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      known_computers: [{...knownComputer, device_private_pkcs8: 'test-private-marker'.repeat(300)}],
      quick_links: quickLinks,
    }),
  });
  assert.equal(preferencesRes.status, 200);
  assert.deepEqual(JSON.parse(await preferencesRes.text()).known_computers, [knownComputer]);
  const nextSessions = JSON.parse(await (await net.request('/api/sessions')).text());
  assert.deepEqual(nextSessions.ui_preferences.known_computers, [knownComputer]);
  assert.deepEqual(nextSessions.ui_preferences.quick_links, quickLinks);
  const pool = page.context.Tatai.computers;
  pool.syncPreferences(nextSessions.ui_preferences, savedRecord.agentId);
  const lockedTab = [...page.doc.body.walk()].find((el) => el.dataset?.computerId === knownComputer.agent_id);
  assert.match(lockedTab.textContent, /mac_mini待解锁/);
  lockedTab.click();
  assert.equal(pool.activeId(), savedRecord.agentId);
  assert.equal(page.doc.getElementById('bind-computer-slug').value, 'jingang');
  assert.equal(page.doc.getElementById('bind-computer-alias').value, 'mac_mini');
  page.doc.querySelector('.computer-bind-close').click();

  const messagesRes = await net.request(`/api/sessions/${SID}/messages`);
  assert.equal(messagesRes.status, 200);
  const messagesJson = await messagesRes.json();
  assert.equal(messagesJson.messages.length, 2);
  assert.ok(messagesJson.messages[0].text.includes(info.secrets.msg));

  // SSE /api/events subscription + real-time push triggered by remote POST /api/sessions/<sid>/pin!
  const sse = net.events('/api/events');
  t.after(() => sse.close());
  const sseMessages = [];
  sse.onmessage = (ev) => sseMessages.push(ev.data);
  await until(() => sse.readyState === 1 && sseMessages.length >= 1, 'initial SSE event');
  const countBeforePin = sseMessages.length;

  const pinRes = await net.request(`/api/sessions/${SID}/pin`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ pinned: true }),
  });
  assert.equal(pinRes.status, 200);
  assert.equal((await pinRes.json()).pinned, true);
  await until(() => sseMessages.length > countBeforePin, 'live SSE push after pin');

  const pinnedList = await (await net.request('/api/sessions')).json();
  assert.equal(pinnedList.sessions[0].pinned, true);

  const unpinRes = await net.request(`/api/sessions/${SID}/pin`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ pinned: false }),
  });
  assert.equal((await unpinRes.json()).pinned, false);

  // Encrypted image via Tatai.net.image -> blob: URL with exact PNG bytes.
  const imgUrl = await net.image(`/api/sessions/${SID}/images/0/0`, () => {});
  assert.match(imgUrl, /^blob:/);
  const fetchedImgBytes = new Uint8Array(await (await fetch(imgUrl)).arrayBuffer());
  assert.deepEqual([...fetchedImgBytes], [...PNG], 'decrypted inline image bytes match PNG');

  // Upload image -> 201 -> fetch uploaded image back as blob: URL.
  const uploadRes = await net.upload(`/api/sessions/${SID}/uploads`, new Blob([PNG], { type: 'image/png' }), 'image/png');
  assert.equal(uploadRes.status, 201);
  const uploadJson = await uploadRes.json();
  const uploadedBlobUrl = await net.image(uploadJson.url, () => {});
  assert.match(uploadedBlobUrl, /^blob:/);
  assert.deepEqual([...new Uint8Array(await (await fetch(uploadedBlobUrl)).arrayBuffer())], [...PNG]);

  // Send followup via encrypted channel -> 202 and recorded on computer.
  const followupRes = await net.request(`/api/sessions/${SID}/followup`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ prompt: info.secrets.prompt }),
  });
  assert.equal(followupRes.status, 202);
  const followupsCheck = await bridge.cmd('get_followups');
  assert.equal(followupsCheck.dispatched.length, 1);
  assert.equal(followupsCheck.dispatched[0].spec.clean_prompt, info.secrets.prompt);

  // File preview via encrypted channel.
  const previewRes = await net.request(`/api/sessions/${SID}/file?path=README.md`);
  assert.equal(previewRes.status, 200);
  const previewJson = await previewRes.json();
  assert.equal(previewJson.kind, 'markdown');
  assert.ok(previewJson.content.includes(info.secrets.file));

  // Feishu status is allowed over encrypted channel (200).
  const feishuStatusRes = await net.request('/api/feishu/status');
  assert.equal(feishuStatusRes.status, 200);

  // Blocked sensitive endpoints return 403.
  for (const [m, p, b] of [
    ['GET', '/api/hosts', null],
    ['GET', '/api/remote/status', null],
    ['GET', '/api/remote/devices', null],
    ['POST', '/api/remote/pairing', '{}'],
    ['PUT', '/api/remote/settings', '{"enabled":false}'],
    ['GET', '/auth/bootstrap?ticket=abc', null],
  ]) {
    const r = await net.request(p, {
      method: m,
      headers: b ? { 'Content-Type': 'application/json' } : {},
      body: b,
    });
    assert.equal(r.status, 403, `expected 403 for ${m} ${p}`);
  }

  // 5. Remote approvals & remote_cap enforcement (deny_only -> 403 allow_once / 200 deny; ask -> 200 allow_once).
  const setDenyOnly = await bridge.localHttp('PUT', '/api/permissions', {
    tiers: { codex_cli: 'ask' },
    remote_cap: 'deny_only',
  }, { write: true });
  assert.equal(setDenyOnly.status, 200);

  const { ticket: t1 } = await bridge.cmd('open_approval', { command: info.secrets.cmd });
  const list1Res = await net.request(`/api/approvals?session_id=${SID}&state=pending%2Capproved`);
  assert.equal(list1Res.status, 200);
  const list1 = await list1Res.json();
  assert.equal(list1.approvals.length, 1);
  assert.equal(list1.approvals[0].id, t1.id);
  assert.equal(list1.approvals[0].actions.includes('allow_once'), false, 'deny_only strips allow_once');
  assert.equal(list1.approvals[0].actions.includes('allow_session'), false, 'deny_only strips allow_session');
  assert.equal(list1.approvals[0].actions.includes('deny'), true);

  const allowForbidden = await net.request(`/api/approvals/${t1.id}/decide`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ decision: 'allow_once' }),
  });
  assert.equal(allowForbidden.status, 403, 'allow_once must be 403 under deny_only');

  const denyOk = await net.request(`/api/approvals/${t1.id}/decide`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ decision: 'deny' }),
  });
  assert.equal(denyOk.status, 200);
  const denyJson = await denyOk.json();
  assert.equal(denyJson.ticket.state, 'denied');
  assert.equal(denyJson.ticket.decided_by.via, 'remote');
  assert.equal(denyJson.ticket.decided_by.device_id, savedRecord.deviceId);

  const setAsk = await bridge.localHttp('PUT', '/api/permissions', { remote_cap: 'ask' }, { write: true });
  assert.equal(setAsk.status, 200);
  const { ticket: t2 } = await bridge.cmd('open_approval', { command: 'git status' });
  const list2 = await (await net.request(`/api/approvals?session_id=${SID}&state=pending`)).json();
  assert.equal(list2.approvals[0].actions.includes('allow_once'), true, 'ask remote_cap allows allow_once');

  const allowOk = await net.request(`/api/approvals/${t2.id}/decide`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ decision: 'allow_once' }),
  });
  assert.equal(allowOk.status, 200);
  const allowJson = await allowOk.json();
  assert.equal(allowJson.ticket.state, 'approved');
  assert.equal(allowJson.ticket.decided_by.via, 'remote');
  assert.equal(allowJson.ticket.decided_by.device_id, savedRecord.deviceId);

  const { resolutions } = await bridge.cmd('get_resolutions');
  assert.deepEqual(resolutions.map((r) => [r.decision, r.decided_by.via]), [['deny', 'remote'], ['allow_once', 'remote']]);

  // 6. Computer offline -> waiting:offline -> computer restarts RelayService -> self-healing reconnect + SSE!
  const sessionBeforeOffline = conn.status.session;
  await bridge.cmd('stop_relay');
  await until(() => conn.status.state === 'waiting' && conn.status.reason === 'offline', 'offline state');
  assert.equal(conn.status.agentOnline, false);
  assert.match(page.doc.querySelector('.tatai-relay-line').textContent, /电脑不在线/);
  const offlineBanner = page.doc.querySelector('#computer-status-banner');
  assert.ok(offlineBanner && !offlineBanner.hidden, 'single inline #computer-status-banner should appear when computer is offline');
  assert.equal(page.doc.querySelector('.tatai-relay-banner'), null, 'fixed .tatai-relay-banner must not duplicate #computer-status-banner');
  assert.equal(sse.readyState, 0, 'SSE returns to CONNECTING while computer is offline');
  await assert.rejects(net.request('/api/sessions'), (err) => err?.name === 'TypeError' && err.message === 'Failed to fetch');

  await bridge.cmd('start_relay');
  conn.nudge();
  await until(() => conn.status.state === 'connected' && conn.status.session > sessionBeforeOffline, 'recovered connection');
  await until(() => sse.readyState === 1, 'SSE reopened after computer returned online');
  const countBeforeBump = sseMessages.length;
  await bridge.cmd('bump_event');
  await until(() => sseMessages.length > countBeforeBump, 'SSE receives live event after recovery');
  assert.equal((await net.request('/api/sessions')).status, 200);

  // 7. T18 forged unauthenticated revocation (loopback relay) MUST NOT delete device key; authentic revocation MUST.
  if (!realRelay) {
    // 7a. Plaintext ERROR(revoked) from relay -> NOT terminal, key stays intact, reconnect succeeds.
    const sessBeforeForge1 = conn.status.session;
    const f1 = await bridge.cmd('inject_forged_error', { code: 34 });
    assert.ok(f1.sent >= 1);
    await until(() => conn.status.state === 'waiting', 'waiting after forged ERROR(revoked)');
    assert.equal(conn.status.terminal, false, 'T18: forged ERROR(revoked) must not terminate connection');
    assert.equal(conn.status.reason, 'interrupted');
    assert.notEqual(idb.rawGet(savedRecord.agentId), null, 'T18: local key MUST survive forged ERROR(revoked)');
    conn.nudge();
    await until(() => conn.status.state === 'connected' && conn.status.session > sessBeforeForge1, 'reconnect after forged ERROR');

    // 7b. Plaintext inner ALERT(revoked) injected by relay -> NOT terminal, key stays intact, reconnect succeeds.
    const sessBeforeForge2 = conn.status.session;
    const f2 = await bridge.cmd('inject_forged_alert', { code: 34 });
    assert.ok(f2.sent >= 1);
    await until(() => conn.status.state === 'waiting', 'waiting after forged ALERT(revoked)');
    assert.equal(conn.status.terminal, false, 'T18: forged ALERT(revoked) must not terminate connection');
    assert.equal(conn.status.reason, 'interrupted');
    assert.notEqual(idb.rawGet(savedRecord.agentId), null, 'T18: local key MUST survive forged ALERT(revoked)');
    conn.nudge();
    await until(() => conn.status.state === 'connected' && conn.status.session > sessBeforeForge2, 'reconnect after forged ALERT');
    assert.equal((await net.request('/api/sessions')).status, 200);
  }

  // Backup record so we can also test authenticated device_not_recognized on a fresh page load after revocation.
  const staleRecordBackup = { ...savedRecord };

  // 7c. Authentic revocation from computer -> encrypted CLOSE(revoked) -> key deleted & removed page shown!
  const revokeRes = await bridge.localHttp('POST', `/api/remote/devices/${savedRecord.deviceId}/revoke`, {}, { write: true });
  assert.equal(revokeRes.status, 200);
  assert.equal(revokeRes.data.revoked, true);

  await until(() => conn.status.terminal && conn.status.reason === 'revoked', 'authenticated revocation');
  assert.equal(conn.status.code, 34);
  assert.equal(idb.rawGet(savedRecord.agentId), null, 'local pairing record deleted on authenticated revocation');
  await until(() => page.allText().some((txt) => txt.includes('电脑端已更换访问密码或移除了本浏览器缓存')), 'revoked PIN reauth prompt');
  await until(() => sse.readyState === 2, 'SSE closed after revocation');
  assert.equal(net.canStream(), false);

  // 7d. Stale browser reconnecting after revocation receives authenticated CLOSE(device_not_recognized) and clears storage.
  idb.rawPut(staleRecordBackup);
  const reloadPage = launchShellPage({ url: `${info.gateway_url}/`, shellJs, idb, localStorageMap });
  t.after(() => reloadPage.dispose());
  const reloadConn = reloadPage.context.Tatai.relay.connection;
  await until(() => reloadConn.status.terminal && reloadConn.status.reason === 'revoked', 'device_not_recognized on reload');
  assert.equal(reloadConn.status.code, 33);
  assert.equal(idb.rawGet(savedRecord.agentId), null, 'stale pairing record deleted on authenticated refusal');
  await until(() => reloadPage.allText().some((txt) => txt.includes('电脑端已更换访问密码或移除了本浏览器缓存')), 'revoked PIN reauth screen after reload');

  // 8. Final wiretap & real relay debug log zero-plaintext verification!
  const wireCheck = await bridge.cmd('wiretap_check', {
    secrets: [
      info.secrets.title,
      info.secrets.msg,
      info.secrets.prompt,
      info.secrets.file,
      info.secrets.cmd,
      SID,
      info.board_token,
      info.connector_token,
      pairingSecret,
      '/api/sessions',
      '/api/approvals',
    ],
  });
  assert.ok(wireCheck.wire_bytes > 0, 'relay forwarded encrypted traffic');
  assert.deepEqual(wireCheck.leaked, [], `plaintext leaked to relay wire/logs: ${JSON.stringify(wireCheck.leaked)}`);
}

test('real built strict-CSP web shell E2E over loopback relay + real Board', { skip: SKIP_BASE, timeout: 120000 }, async (t) => {
  await runFullShellMatrix(t, { realRelay: false });
});

test('real built strict-CSP web shell E2E over real TataiRelay + real Board', { skip: SKIP_REAL_RELAY, timeout: 120000 }, async (t) => {
  await runFullShellMatrix(t, { realRelay: true });
});
