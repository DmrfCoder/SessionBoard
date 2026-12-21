// Comprehensive UI tests for M4-1 (6-tab Settings + Pure-SVG QR + SAS pairing),
// M4-2 (Health Panel & one-click repair), M4-3 (6-step Onboarding Wizard),
// relay-shell graceful degradation, strict-CSP PDF preview, and host-matrix G5/G7/G12/G15/G16.

'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {pathToFileURL} = require('node:url');
const vm = require('node:vm');

const ROOT = path.resolve(__dirname, '..');
const LEGACY_DIR = path.join(ROOT, 'web', 'src', 'legacy');
const legacy = (...names) => names.map((n) => fs.readFileSync(path.join(LEGACY_DIR, n), 'utf8')).join('\n');

async function importWebModule(relPath) {
  return import(pathToFileURL(path.join(ROOT, 'web', 'src', relPath)).href);
}

// ----- Minimal strict-CSP DOM harness ----------------------------------------------------------------------

class MockText {
  constructor(text) {
    this.nodeType = 3;
    this.textContent = String(text);
    this.parentNode = null;
  }
  *walk() { yield this; }
}

class MockElement {
  constructor(doc, tag, ns = null) {
    this.ownerDocument = doc;
    this.tagName = String(tag).toUpperCase();
    this.namespaceURI = ns;
    this.children = [];
    this.childNodes = [];
    this.attributes = new Map();
    this.listeners = new Map();
    this.dataset = {};
    this.parentNode = null;
    this.hidden = false;
    this.disabled = false;
    this.readOnly = false;
    this.checked = false;
    this.selected = false;
    this.focused = false;
    this._value = '';
    this._text = '';
    this._classes = new Set();
    this.classList = {
      add: (...cs) => { for (const c of cs) if (c) this._classes.add(c); },
      remove: (...cs) => { for (const c of cs) this._classes.delete(c); },
      toggle: (c, force) => {
        if (force === undefined) {
          if (this._classes.has(c)) { this._classes.delete(c); return false; }
          this._classes.add(c); return true;
        }
        if (force) this._classes.add(c); else this._classes.delete(c);
        return Boolean(force);
      },
      contains: (c) => this._classes.has(c),
    };
  }
  get className() { return [...this._classes].join(' '); }
  set className(v) {
    this._classes.clear();
    for (const part of String(v || '').split(/\s+/).filter(Boolean)) this._classes.add(part);
  }
  get id() { return this.attributes.get('id') || ''; }
  set id(v) { this.attributes.set('id', String(v)); }
  get value() { return this._value; }
  set value(v) { this._value = String(v ?? ''); }
  get options() { return this.children.filter((c) => c.tagName === 'OPTION'); }
  get textContent() {
    if (this.childNodes.length) return this.childNodes.map((c) => c.textContent).join('');
    return this._text;
  }
  set textContent(v) {
    this.children = [];
    this.childNodes = [];
    this._text = String(v ?? '');
  }
  setAttribute(name, val) {
    this.attributes.set(String(name), String(val));
    if (name === 'class') this.className = val;
    if (name.startsWith('data-')) {
      const camel = name.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      this.dataset[camel] = String(val);
    }
  }
  getAttribute(name) { return this.attributes.has(name) ? this.attributes.get(name) : null; }
  removeAttribute(name) { this.attributes.delete(name); }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  removeEventListener(type, fn) {
    const arr = this.listeners.get(type);
    if (!arr) return;
    const idx = arr.indexOf(fn);
    if (idx >= 0) arr.splice(idx, 1);
  }
  dispatchEvent(evt) {
    const e = typeof evt === 'string' ? {type: evt} : evt;
    if (!e.target) e.target = this;
    if (!e.preventDefault) e.preventDefault = () => {};
    if (!e.stopPropagation) e.stopPropagation = () => {};
    for (const fn of [...(this.listeners.get(e.type) || [])]) fn(e);
  }
  click() {
    if (this.disabled) return;
    this.dispatchEvent({type: 'click', target: this});
  }
  focus() {
    this.focused = true;
    if (this.ownerDocument) this.ownerDocument.activeElement = this;
  }
  blur() {
    this.focused = false;
    if (this.ownerDocument && this.ownerDocument.activeElement === this) {
      this.ownerDocument.activeElement = null;
    }
  }
  contains(node) {
    if (!node) return false;
    for (const el of this.walk()) {
      if (el === node) return true;
    }
    return false;
  }
  append(...nodes) {
    for (const n of nodes) {
      if (n === null || n === undefined) continue;
      const item = typeof n === 'string' || typeof n === 'number' ? new MockText(n) : n;
      item.parentNode = this;
      this.childNodes.push(item);
      if (item.nodeType !== 3) this.children.push(item);
    }
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.childNodes = [];
    this._text = '';
    this.append(...nodes);
  }
  remove() {
    if (!this.parentNode) return;
    const p = this.parentNode;
    p.children = p.children.filter((c) => c !== this);
    p.childNodes = p.childNodes.filter((c) => c !== this);
    this.parentNode = null;
  }
  *walk() {
    yield this;
    for (const c of this.children) yield* c.walk();
  }
  querySelectorAll(selector) {
    const matches = [];
    for (const el of this.walk()) {
      if (el === this) continue;
      if (matchesSimpleSelector(el, selector)) matches.push(el);
    }
    return matches;
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
}

function matchesSimpleSelector(el, selector) {
  const s = selector.trim();
  if (s.startsWith('#')) return el.id === s.slice(1);
  if (s.startsWith('.')) return el.classList.contains(s.slice(1));
  if (s.includes('[')) {
    const tagMatch = /^([a-zA-Z0-9]+)/.exec(s);
    if (tagMatch && el.tagName !== tagMatch[1].toUpperCase()) return false;
    const attrs = [...s.matchAll(/\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\]/g)];
    if (!attrs.length) return false;
    for (const [, attr, expected] of attrs) {
      const actual = el.getAttribute(attr);
      if (expected === undefined ? actual === null : actual !== expected) return false;
    }
    return true;
  }
  return el.tagName === s.toUpperCase();
}

function createMockDocument() {
  const docListeners = new Map();
  const doc = {
    body: null,
    documentElement: null,
    activeElement: null,
    createElement: (tag) => new MockElement(doc, tag),
    createElementNS: (ns, tag) => new MockElement(doc, tag, ns),
    createTextNode: (t) => new MockText(t),
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const arr = docListeners.get(type);
      if (!arr) return;
      const idx = arr.indexOf(fn);
      if (idx >= 0) arr.splice(idx, 1);
    },
    getElementById(id) {
      for (const el of doc.documentElement.walk()) {
        if (el.id === id) return el;
      }
      return null;
    },
    querySelector: (s) => doc.documentElement.querySelector(s),
    querySelectorAll: (s) => doc.documentElement.querySelectorAll(s),
  };
  doc.documentElement = new MockElement(doc, 'html');
  doc.body = new MockElement(doc, 'body');
  const modalRoot = new MockElement(doc, 'div');
  modalRoot.id = 'console-modal-root';
  doc.body.append(modalRoot);
  doc.documentElement.append(doc.body);
  return {doc, modalRoot};
}

function makeFakeNet(routes) {
  const calls = [];
  return {
    calls,
    async request(rawPath, init = {}) {
      const method = (init.method || 'GET').toUpperCase();
      const body = init.body ? JSON.parse(init.body) : undefined;
      calls.push({method, path: rawPath, body});
      const basePath = rawPath.split('?')[0];
      const key = `${method} ${basePath}`;
      const handler = routes[key] || routes[`${method} ${rawPath}`];
      if (!handler) {
        return {ok: false, status: 404, text: async () => JSON.stringify({error: 'not_found', path: rawPath})};
      }
      const res = typeof handler === 'function' ? await handler({path: rawPath, method, body}) : handler;
      const status = res.status ?? (res.ok === false ? 400 : 200);
      const data = res.data !== undefined ? res.data : res;
      return {
        ok: status >= 200 && status < 300,
        status,
        text: async () => JSON.stringify(data),
        json: async () => data,
      };
    },
  };
}

function sampleHealth({translocated = false, unverified = false} = {}) {
  return {
    schema: 1,
    checked_at: 1700000000,
    probed: true,
    overall_status: translocated ? 'error' : 'warn',
    issue_count: translocated ? 3 : 2,
    allow_hook_registration: !translocated,
    app_location: {
      allow_hook_registration: !translocated,
      translocated,
      warning: translocated ? '请先将应用移入“应用程序”文件夹后再安装宿主插件' : null,
    },
    hosts: {
      codex: {
        host: 'codex', display_name: 'Codex', installed: true,
        version_status: 'supported', health_level: 'ok',
        detection: {installed: true, cli_version: '0.114.0', verified_range: '>=0.110.0'},
        hooks: {configured: true}, issues: [], can_repair: true,
      },
      claude: {
        host: 'claude', display_name: 'Claude', installed: true,
        version_status: unverified ? 'unverified' : 'supported',
        status_message: unverified ? '未验证的版本，可能不稳定（已验证 <=2.0.0）' : null,
        health_level: unverified ? 'warn' : 'ok',
        detection: {installed: true, cli_version: unverified ? '9.9.9' : '1.0.40', verified_range: '>=1.0.0 <2.0.0'},
        hooks: {configured: false},
        issues: unverified ? [{severity: 'warn', code: 'unverified_version', message: '未验证的版本，可能不稳定'}] : [],
        can_repair: true,
      },
      antigravity: {
        host: 'antigravity', display_name: 'Antigravity', installed: true,
        version_status: 'supported', health_level: 'warn',
        detection: {installed: true, app_version: '2.1.0'},
        hooks: {configured: true, transport_mode: 'app', sidecar_connected: false},
        issues: [{severity: 'warn', code: 'sidecar_disconnected', message: 'Sidecar 尚未连接'}],
        can_repair: true,
      },
      trae: {
        host: 'trae', display_name: 'TRAE', installed: false,
        version_status: 'missing', health_level: 'missing',
        detection: {installed: false}, hooks: {configured: false}, issues: [], can_repair: false,
      },
    },
    hook_failures: {
      total: 2,
      recent_24h: 1,
      categories: {lsof_timeout: 1, launchd: 1},
      recent: [{time: 1700000000, action: 'ensure_server', category: 'lsof_timeout', error: 'lsof timed out'}],
    },
    spool_pending: 3,
    remote: {enabled: true, state: 'online', message: '已连接'},
    feishu: {enabled: true, connection_state: 'failed', available: false, last_error: '长连接握手失败'},
    runtime: {version: '1.0.0', content_hash: 'abcdef1234567890', license: 'Apache-2.0', data_dir: '/tmp/tatai-test'},
  };
}

function samplePermissions({configured = false, allowRemote = false, local = true} = {}) {
  return {
    configured,
    local,
    allow_remote_settings: allowRemote,
    remote_cap: 'auto_edit',
    default_ttl: 600,
    ttl_by_endpoint: {codex_cli: 900},
    tiers: {
      codex_app: 'turbo', codex_cli: 'turbo',
      claude_app: 'turbo', claude_cli: 'turbo',
      antigravity_app: 'host', antigravity_cli: 'turbo', trae: 'host',
    },
    recommended_tiers: {
      codex_app: 'ask', codex_cli: 'ask',
      claude_app: 'ask', claude_cli: 'ask',
      antigravity_app: 'host', antigravity_cli: 'ask', trae: 'host',
    },
    endpoints: {
      codex_app: {endpoint: 'codex_app', display_name: 'Codex 桌面端', tier: 'turbo', allowed_tiers: ['ask', 'auto_edit', 'turbo'], default_tier: 'ask', readonly: false},
      codex_cli: {endpoint: 'codex_cli', display_name: 'Codex CLI', tier: 'turbo', allowed_tiers: ['ask', 'auto_edit', 'turbo'], default_tier: 'ask', readonly: false},
      claude_app: {endpoint: 'claude_app', display_name: 'Claude 桌面端', tier: 'turbo', allowed_tiers: ['ask', 'auto_edit', 'turbo'], default_tier: 'ask', readonly: false},
      claude_cli: {endpoint: 'claude_cli', display_name: 'Claude CLI', tier: 'turbo', allowed_tiers: ['ask', 'auto_edit', 'turbo'], default_tier: 'ask', readonly: false},
      antigravity_app: {endpoint: 'antigravity_app', display_name: 'Antigravity 桌面端', tier: 'host', allowed_tiers: ['host'], default_tier: 'host', readonly: true},
      antigravity_cli: {endpoint: 'antigravity_cli', display_name: 'Antigravity CLI', tier: 'turbo', allowed_tiers: ['ask', 'auto_edit', 'turbo'], default_tier: 'ask', readonly: false},
      trae: {endpoint: 'trae', display_name: 'TRAE IDE', tier: 'host', allowed_tiers: ['host'], default_tier: 'host', readonly: true},
    },
    remote_cap_options: [
      {id: null, label: '不限制'},
      {id: 'deny_only', label: '仅允许拒绝'},
      {id: 'ask', label: '最高「每次询问」'},
      {id: 'auto_edit', label: '最高「自动放行编辑」'},
      {id: 'turbo', label: '最高「完全免授权」'},
    ],
  };
}

// ----- 1. Pure-SVG QR Code Encoder -------------------------------------------------------------------------

test('Pure-SVG QR encoder builds valid ISO 18004 matrix and zero-inline-style SVG', async () => {
  const {encodeQrMatrix, createQrSvgElement} = await importWebModule('settings/qr.js');
  const sampleUrl = 'https://relay.example.com/pair#v=1&a=AAAAAAAAAAAAAAAAAAAAAA&s=BBBBBBBBBBBBBBBBBBBBBB';
  const qr = encodeQrMatrix(sampleUrl);
  assert.ok(qr.version >= 4 && qr.version <= 12, `unexpected QR version ${qr.version}`);
  assert.equal(qr.size, qr.version * 4 + 17);

  // Verify 7x7 finder patterns at top-left, top-right, bottom-left.
  for (const [or, oc] of [[0, 0], [0, qr.size - 7], [qr.size - 7, 0]]) {
    assert.equal(qr.isDark(or, oc), true);
    assert.equal(qr.isDark(or + 3, oc + 3), true);
    assert.equal(qr.isDark(or + 1, oc + 1), false);
    assert.equal(qr.isDark(or + 6, oc + 6), true);
  }

  const {doc} = createMockDocument();
  const svg = createQrSvgElement(doc, sampleUrl, {className: 'cn-qr-svg'});
  assert.equal(svg.tagName, 'SVG');
  assert.equal(svg.getAttribute('role'), 'img');
  assert.equal(svg.getAttribute('style'), null, 'SVG must have zero inline style attribute');
  assert.match(svg.getAttribute('viewBox'), /^0 0 \d+ \d+$/);
  const pathEl = svg.querySelector('path');
  assert.ok(pathEl && pathEl.getAttribute('d').length > 200);
  assert.equal(pathEl.getAttribute('style'), null);
});

// ----- 2. Settings 6-Tab Console (Local Mode) --------------------------------------------------------------

test('Settings 6 tabs cover hosts, permissions (never preselect turbo), QR+SAS remote, Feishu, storage, about', async () => {
  const {createSettings, buildEditablePermissionsState} = await importWebModule('settings/index.js');

  // Verify buildEditablePermissionsState never preselects turbo when unconfigured
  const unconf = buildEditablePermissionsState(samplePermissions({configured: false}));
  assert.equal(unconf.tiers.codex_cli, 'ask');
  assert.equal(unconf.tiers.claude_cli, 'ask');
  assert.equal(unconf.tiers.antigravity_cli, 'ask');
  assert.equal(unconf.tiers.antigravity_app, 'host');
  assert.equal(unconf.tiers.trae, 'host');
  assert.equal(Object.values(unconf.tiers).includes('turbo'), false);

  const {doc} = createMockDocument();
  let pairingReqs = [{attempt_id: 'a1b2c3d4e5f60708', device_name: 'iPhone 16 Pro', verification_code: '482 913', expires_in: 110}];
  let devices = [{device_id: 'dev-1', name: 'Old Phone', paired_at: 1700000000, last_seen: 1700000100, online: true}];
  let onboardingReopened = false;

  const net = makeFakeNet({
    'GET /api/admin/health': () => sampleHealth({translocated: false, unverified: true}),
    'GET /api/antigravity-transport': () => ({mode: 'app', sidecar_connected: false, cli_available: true}),
    'POST /api/antigravity-transport': ({body}) => ({ok: true, mode: body.mode, cli_available: true}),
    'POST /api/admin/hosts/claude/install': () => ({ok: true, host: 'claude', action: 'install'}),
    'GET /api/permissions': () => samplePermissions({configured: false}),
    'PUT /api/permissions': ({body}) => ({ok: true, ...samplePermissions({configured: true}), ...body}),
    'GET /api/remote/status': () => ({enabled: true, state: 'online', message: '已连接', slug_status: 'ok'}),
    'GET /api/remote/settings': () => ({enabled: true, relay_url: 'https://jofun.net/tower', custom_slug: 'xue', access_pin: '654321', agent_name: 'MacBook', allow_folder_browse: true, allow_global_settings: false, confirmation_timeout: 120}),
    'PUT /api/remote/settings': ({body}) => ({ok: true, settings: body, status: {enabled: body.enabled, state: 'online', slug_status: 'ok', access_url: `https://jofun.net/tower/${body.custom_slug}`}}),
    'POST /api/remote/pairing': () => ({ok: true, pairing_url: 'https://relay.example.com/pair#v=1&a=AAA&s=BBB', expires_in: 300}),
    'GET /api/remote/pairing/requests': () => ({requests: pairingReqs}),
    'POST /api/remote/pairing/requests/a1b2c3d4e5f60708/confirm': () => { pairingReqs = []; return {ok: true, confirmed: true}; },
    'GET /api/remote/devices': () => ({devices}),
    'POST /api/remote/devices/dev-1/revoke': () => { devices = []; return {ok: true, revoked: true}; },
    'POST /api/remote/identity/reset': () => ({ok: true, agent_id: 'new-agent'}),
    'GET /api/feishu/settings': () => ({enabled: false, domain: 'feishu', app_id: 'cli_abc', app_secret_set: true, recipient: null, allowed_operators: [], categories: {completion: true, approval: true, question: true, error: true}, endpoints: null, projects: null}),
    'GET /api/feishu/status': () => ({enabled: false, connection_state: 'idle', detected_open_id: 'ou_captured_123', setup_steps: []}),
    'POST /api/feishu/test-token': () => ({ok: true, expires_in: 7200}),
    'PUT /api/feishu/settings': ({body}) => ({ok: true, settings: {...body, app_secret_set: true}, status: {enabled: true, connection_state: 'connected', detected_open_id: 'ou_captured_123'}}),
    'POST /api/feishu/test-card': () => ({ok: true, message_id: 'om_123'}),
    'GET /api/admin/storage': () => ({db_path: '/tmp/tatai/board-state.sqlite3', db_size_bytes: 65536, schema_version: 2, total_data_bytes: 131072, ephemeral_total_bytes: 4096, table_counts: {observed_sessions: 5}, directories: {uploads: {files: 2, bytes: 4096}}}),
    'POST /api/admin/storage/prune': ({body}) => ({ok: true, prune: {dry_run: body.dry_run, removed_files: 2, removed_bytes: 4096}}),
    'POST /api/admin/storage/clear': ({body}) => ({ok: true, cleared: body}),
    'GET /api/admin/app-prefs': () => ({app_prefs: {onboarding_completed: true, onboarding_dismissed: false, auto_open_at_login: true}}),
    'PUT /api/admin/app-prefs': ({body}) => ({ok: true, app_prefs: {onboarding_completed: true, onboarding_dismissed: false, ...body}}),
  });

  const settings = createSettings({
    net,
    isRelay: false,
    document: doc,
    setIntervalFn: () => 1,
    clearIntervalFn: () => {},
    onOpenOnboarding: () => { onboardingReopened = true; },
  });

  // Tab 1: Hosts
  await settings.open('hosts');
  assert.equal(settings.isOpen(), true);
  assert.ok(doc.querySelector('[data-host-card="codex"]'));
  assert.ok(doc.querySelector('[data-host-card="claude"]'));
  doc.querySelector('[data-host-action="install"][data-host="claude"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(net.calls.some((c) => c.method === 'POST' && c.path === '/api/admin/hosts/claude/install'));
  doc.querySelector('[data-agy-mode="cli"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(net.calls.some((c) => c.method === 'POST' && c.path === '/api/antigravity-transport' && c.body.mode === 'cli'));

  // Tab 2: Permissions
  await settings.switchTab('permissions');
  assert.equal(doc.querySelector('[data-endpoint-tier="codex_cli"]').value, 'ask');
  assert.equal(doc.querySelector('[data-endpoint-tier="claude_cli"]').value, 'ask');
  // Batch set auto_edit
  doc.querySelector('[data-batch-tier="auto_edit"]').click();
  assert.equal(doc.querySelector('[data-endpoint-tier="codex_cli"]').value, 'auto_edit');
  // Selecting turbo shows risk warning
  const claudeSel = doc.querySelector('[data-endpoint-tier="claude_cli"]');
  claudeSel.value = 'turbo';
  claudeSel.dispatchEvent({type: 'change', target: claudeSel});
  assert.match(doc.body.textContent, /风险提示.*完全免授权/);
  doc.querySelector('[data-action="save-permissions"]').click();
  await new Promise((r) => setTimeout(r, 10));
  const permPut = net.calls.find((c) => c.method === 'PUT' && c.path === '/api/permissions');
  assert.ok(permPut && permPut.body.configured === true && permPut.body.tiers.codex_cli === 'auto_edit');

  // Tab 3: Remote custom slug + 6-digit PIN + permanent SVG QR + Reset identity
  await settings.switchTab('remote');
  assert.equal(doc.querySelector('[data-field="custom-slug"]').value, 'xue');
  assert.equal(doc.querySelector('[data-field="access-pin"]').value, '654321');
  assert.equal(doc.querySelector('[data-field="access-url"]').value, 'https://jofun.net/tower/xue');
  assert.ok(doc.querySelector('.cn-qr-svg'), 'Permanent QR SVG for custom URL should be rendered locally');
  const slugField = doc.querySelector('[data-field="custom-slug"]');
  slugField.value = 'my-tower';
  slugField.dispatchEvent({type: 'input', target: slugField});
  doc.querySelector('[data-action="save-remote-settings"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(net.calls.some((c) => c.method === 'PUT' && c.path === '/api/remote/settings' && c.body.custom_slug === 'my-tower' && c.body.access_pin === '654321'));
  // Reset identity double-confirmation
  doc.querySelector('[data-action="ask-reset-identity"]').click();
  doc.querySelector('[data-action="confirm-reset-identity"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(net.calls.some((c) => c.method === 'POST' && c.path === '/api/remote/identity/reset' && c.body.confirm === true));

  // Tab 4: Feishu verify & connect + adopt detected_open_id + test card
  await settings.switchTab('feishu');
  assert.match(doc.body.textContent, /Secret 已设置/);
  doc.querySelector('[data-action="feishu-test-token"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(net.calls.some((c) => c.method === 'POST' && c.path === '/api/feishu/test-token'));
  assert.match(doc.body.textContent, /使用长连接接收回调.*card\.action\.trigger/);
  doc.querySelector('[data-action="adopt-detected-open-id"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(net.calls.some((c) => c.method === 'PUT' && c.path === '/api/feishu/settings' && c.body.adopt_detected_open_id === true));
  doc.querySelector('[data-action="feishu-test-card"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(net.calls.some((c) => c.method === 'POST' && c.path === '/api/feishu/test-card'));

  // Tab 5: Storage dry-run preview & CLEAR confirmation gate
  await settings.switchTab('storage');
  doc.querySelector('[data-action="storage-prune-preview"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(net.calls.some((c) => c.method === 'POST' && c.path === '/api/admin/storage/prune' && c.body.dry_run === true));
  assert.equal(doc.querySelector('[data-action="storage-clear-all"]').disabled, true);
  const clearInput = doc.querySelector('[data-field="clear-confirm-input"]');
  clearInput.value = 'CLEAR';
  clearInput.dispatchEvent({type: 'input', target: clearInput});
  assert.equal(doc.querySelector('[data-action="storage-clear-all"]').disabled, false);
  doc.querySelector('[data-action="storage-clear-all"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(net.calls.some((c) => c.method === 'POST' && c.path === '/api/admin/storage/clear' && c.body.confirm === 'CLEAR'));

  // Tab 6: About & auto-open toggle & reopen onboarding
  await settings.switchTab('about');
  assert.match(doc.body.textContent, /Apache-2\.0/);
  assert.match(doc.body.textContent, /端到端加密/);
  const autoOpen = doc.querySelector('[data-field="auto-open-at-login"]');
  autoOpen.checked = false;
  autoOpen.dispatchEvent({type: 'change', target: autoOpen});
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(net.calls.some((c) => c.method === 'PUT' && c.path === '/api/admin/app-prefs' && c.body.auto_open_at_login === false));
  doc.querySelector('[data-action="reopen-onboarding"]').click();
  assert.equal(onboardingReopened, true);
  assert.equal(settings.isOpen(), false);
});

// ----- 3. Relay Shell Graceful Degradation -----------------------------------------------------------------

test('Settings and Health degrade gracefully in relay shell mode without calling local-only admin endpoints', async () => {
  const {createSettings} = await importWebModule('settings/index.js');
  const {createHealth} = await importWebModule('health/index.js');
  const {doc} = createMockDocument();
  const net = makeFakeNet({
    'GET /api/permissions': () => samplePermissions({configured: true, allowRemote: false, local: false}),
    'GET /api/remote/pairing/requests': () => ({requests: [{attempt_id: '1122334455667788', device_name: 'iPad', verification_code: '654 321', expires_in: 90}]}),
    'POST /api/remote/pairing/requests/1122334455667788/reject': () => ({ok: true, rejected: true}),
    'GET /api/antigravity-transport': () => ({mode: 'app', sidecar_connected: true, cli_available: true}),
    'GET /api/feishu/settings': () => ({enabled: false, mode: 'shared', domain: 'feishu', app_id: '', app_secret_set: false, recipient: null, allowed_operators: [], categories: {completion: true, approval: true, question: true, error: true}, endpoints: null, projects: null}),
    'GET /api/feishu/status': () => ({enabled: false, mode: 'shared', connection_state: 'idle', shared_bound: false, shared_bot_name: 'Tower', setup_steps: []}),
  });

  const settings = createSettings({net, isRelay: true, document: doc, setIntervalFn: () => 1, clearIntervalFn: () => {}});
  await settings.open();
  assert.match(doc.body.textContent, /当前为远程连接，宿主插件与数据清理请在电脑端设置/);
  assert.equal(doc.querySelector('[data-endpoint-tier="codex_cli"]').disabled, true);
  await settings.switchTab('remote');
  assert.equal(doc.querySelector('[data-sas-code="654 321"]').textContent, '654 321');
  doc.querySelector('[data-pairing-action="reject"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(net.calls.some((c) => c.path === '/api/remote/pairing/requests/1122334455667788/reject'));
  await settings.switchTab('feishu');
  assert.ok(doc.querySelector('[data-action="feishu-bind-code"]'), 'Feishu bind code button should be available in relay mode');
  await settings.switchTab('storage');
  settings.close();

  const health = createHealth({net, isRelay: true, document: doc});
  await health.open();
  assert.match(doc.body.textContent, /当前为远程连接模式/);
  health.close();

  assert.equal(net.calls.some((c) => c.path.startsWith('/api/admin/')), false);
  assert.equal(net.calls.some((c) => c.path.startsWith('/api/feishu/')), true);
});

test('Quick links edit, reorder and save through settings on both transports', async () => {
  const {createSettings} = await importWebModule('settings/index.js');
  const {createQuickLinks} = await importWebModule('quick-links.js');
  for (const isRelay of [false, true]) {
    const {doc} = createMockDocument();
    const bar = doc.createElement('div');
    bar.id = 'quick-links-bar';
    doc.body.append(bar);
    let guest = false;
    const quickLinks = createQuickLinks({document: doc, isGuest: () => guest});
    const first = {id: 'first', label: 'First', url: 'https://example.com/first'};
    const second = {id: 'second', label: 'Second', url: 'https://example.com/second'};
    const third = {label: '<b>Plain text</b>', url: 'http://example.com/new'};
    const prefs = {quick_links: [first, second], quick_links_updated_at: 1};
    const net = makeFakeNet({
      'GET /api/ui-preferences': prefs,
      'POST /api/ui-preferences': ({body}) => ({
        quick_links: body.quick_links.map(link => ({id: 'new', ...link})),
        quick_links_updated_at: 2,
      }),
    });
    const settings = createSettings({net, document: doc, isRelay, isGuest: () => guest});
    settings.bindHooks({onQuickLinksSaved: quickLinks.update});
    await settings.open('quick-links');
    const click = text => doc.querySelectorAll('button').find(node => node.textContent === text).click();
    const input = (index, key, value) => {
      const field = doc.querySelectorAll('.quick-links-edit-row')[index].querySelectorAll('input')[key];
      field.value = value;
      field.dispatchEvent('input');
    };
    click('添加入口');
    input(2, 0, third.label);
    input(2, 1, 'javascript:alert(1)');
    click('保存');
    assert.equal(net.calls.length, 1);
    input(2, 1, third.url);
    doc.querySelector('[aria-label="上移第 3 条入口"]').click();
    doc.querySelector('[aria-label="删除第 1 条入口"]').click();
    click('保存');
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(net.calls.at(-1).body, {quick_links: [third, second]});
    assert.equal(bar.hidden, false);
    const [anchor] = bar.querySelectorAll('a');
    assert.equal(anchor.textContent, third.label);
    assert.equal(anchor.href, third.url);
    assert.equal(anchor.target, '_blank');
    assert.equal(anchor.rel, 'noopener noreferrer');
    assert.equal(anchor.querySelector('svg').namespaceURI, 'http://www.w3.org/2000/svg');
    quickLinks.update(prefs);
    assert.equal(bar.querySelector('a').href, third.url);
    quickLinks.update({
      quick_links: [{id: 'bad', label: 'Bad', url: 'data:text/plain,example'}],
      quick_links_updated_at: 3,
    });
    assert.equal(bar.hidden, true);

    settings.close();
    guest = true;
    quickLinks.update(prefs);
    assert.equal(bar.hidden, true);
    await settings.open('quick-links');
    assert.equal(doc.querySelector('[data-settings-tab="quick-links"]'), null);
    settings.close();
  }
});

test('Appearance switches and persists themes in both local and remote settings', async (t) => {
  const {createSettings} = await importWebModule('settings/index.js');
  const {createThemeManager} = await importWebModule('themes/index.js');

  for (const {isRelay, defaultTab} of [
    {isRelay: false, defaultTab: 'hosts'},
    {isRelay: true, defaultTab: 'permissions'},
  ]) {
    const {doc} = createMockDocument();
    doc.readyState = 'loading';
    const stored = new Map();
    const localStorage = {
      getItem: (key) => stored.get(key) ?? null,
      setItem: (key, value) => stored.set(key, value),
    };
    const themes = createThemeManager({document: doc, window: {localStorage}});
    const subscribe = themes.subscribe;
    const themeListener = t.mock.fn();
    t.mock.method(themes, 'subscribe', (render) => subscribe((...args) => {
      themeListener(...args);
      render(...args);
    }));
    const onNotify = t.mock.fn();
    const settings = createSettings({
      net: makeFakeNet({}),
      isRelay,
      document: doc,
      themes,
      onNotify,
      setIntervalFn: () => 1,
      clearIntervalFn: () => {},
    });

    try {
      await settings.open();
      const appearance = doc.querySelector('[data-settings-tab="appearance"]');
      assert.equal(appearance?.textContent, '外观与皮肤');
      assert.equal(doc.querySelector('[role="tab"][aria-selected="true"]').dataset.settingsTab, defaultTab);
      appearance.click();
      const group = doc.querySelector('[role="radiogroup"]');
      const classic = group.querySelector('[role="radio"][data-theme-id="classic"]');
      const peach = group.querySelector('[role="radio"][data-theme-id="peach-cat"]');
      assert.equal(doc.documentElement.dataset.theme, 'classic');
      assert.equal(classic.getAttribute('aria-checked'), 'true');
      assert.equal(peach.getAttribute('aria-checked'), 'false');

      peach.click();
      assert.equal(doc.documentElement.dataset.theme, 'peach-cat');
      assert.equal(localStorage.getItem('tatai.ui.theme'), 'peach-cat');
      assert.deepEqual(onNotify.mock.calls[0]?.arguments, ['已切换为「蜜桃金点猫」皮肤', 'ok']);
      assert.equal(classic.getAttribute('aria-checked'), 'false');
      assert.equal(peach.getAttribute('aria-checked'), 'true');

      classic.click();
      assert.equal(doc.documentElement.dataset.theme, 'classic');
      assert.equal(localStorage.getItem('tatai.ui.theme'), 'classic');
      assert.equal(classic.getAttribute('aria-checked'), 'true');
      assert.equal(peach.getAttribute('aria-checked'), 'false');
      assert.equal(themeListener.mock.callCount(), 2);

      settings.close();
      assert.doesNotThrow(() => themes.set('peach-cat'));
      assert.equal(doc.documentElement.dataset.theme, 'peach-cat');
      assert.equal(themeListener.mock.callCount(), 2);
    } finally {
      settings.close();
      themes.dispose();
    }
  }
});

// ----- 4. Health Panel (M4-2) ------------------------------------------------------------------------------

test('Health panel highlights unverified versions, log failures, spool count, and runs one-click repair/reconnect', async () => {
  const {createHealth} = await importWebModule('health/index.js');
  const {doc} = createMockDocument();
  let summarySeen = null;
  const net = makeFakeNet({
    'GET /api/admin/health': () => sampleHealth({translocated: false, unverified: true}),
    'POST /api/admin/hosts/antigravity/repair': () => ({ok: true, host: 'antigravity', action: 'repair'}),
    'POST /api/remote/reconnect': () => ({ok: true, status: {enabled: true, state: 'online'}}),
    'POST /api/feishu/reconnect': () => ({ok: true, status: {enabled: true, connection_state: 'connected'}}),
  });

  const health = createHealth({
    net,
    isRelay: false,
    document: doc,
    onSummaryChange: (s) => { summarySeen = s; },
  });
  await health.open({probe: true, refresh: true});
  assert.equal(summarySeen.overall_status, 'warn');
  assert.equal(summarySeen.spool_pending, 3);
  assert.match(doc.body.textContent, /未启用（按需安装）/);
  assert.match(doc.body.textContent, /待重放事件 3 条/);
  assert.match(doc.body.textContent, /lsof 端口检查超时/);

  doc.querySelector('[data-health-repair-host="antigravity"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(net.calls.some((c) => c.method === 'POST' && c.path === '/api/admin/hosts/antigravity/repair'));

  doc.querySelector('[data-health-reconnect="feishu"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(net.calls.some((c) => c.method === 'POST' && c.path === '/api/feishu/reconnect'));
  health.close();
});

// ----- 5. First-Run 6-Step Onboarding Wizard (M4-3) --------------------------------------------------------

test('Onboarding auto-open guard, dismiss-later, and 6-step completion without preselecting turbo', async () => {
  const {createOnboarding} = await importWebModule('onboarding/index.js');

  // Guard: already configured -> never auto-opens
  {
    const {doc} = createMockDocument();
    const net = makeFakeNet({
      'GET /api/admin/app-prefs': () => ({app_prefs: {onboarding_completed: false, onboarding_dismissed: false, auto_open_at_login: true}}),
      'GET /api/permissions': () => samplePermissions({configured: true}),
    });
    const ob = createOnboarding({net, isRelay: false, document: doc});
    assert.equal(await ob.maybeAutoOpen(), false);
    assert.equal(ob.isOpen(), false);
  }

  // Full 6-step flow when unconfigured & not dismissed
  const {doc} = createMockDocument();
  let completed = false;
  const net = makeFakeNet({
    'GET /api/admin/app-prefs': () => ({app_prefs: {onboarding_completed: false, onboarding_dismissed: false, auto_open_at_login: true}}),
    'PUT /api/admin/app-prefs': ({body}) => ({ok: true, app_prefs: body}),
    'GET /api/permissions': () => samplePermissions({configured: false}),
    'PUT /api/permissions': ({body}) => ({ok: true, ...samplePermissions({configured: true}), ...body}),
    'GET /api/admin/health': () => sampleHealth({translocated: false, unverified: true}),
    'POST /api/admin/hosts/claude/install': () => ({ok: true, host: 'claude'}),
    'GET /api/remote/settings': () => ({enabled: false, relay_url: ''}),
    'GET /api/remote/status': () => ({enabled: false, state: 'disabled'}),
    'GET /api/remote/pairing/requests': () => ({requests: []}),
  });

  const ob = createOnboarding({
    net,
    isRelay: false,
    document: doc,
    onComplete: () => { completed = true; },
  });
  assert.equal(await ob.maybeAutoOpen(), true);
  assert.equal(ob.currentStep(), 1);
  assert.match(doc.body.textContent, /文稿 \/ 桌面 \/ 下载/);

  // Step 2: Detect
  await ob.goToStep(2);
  assert.match(doc.body.textContent, /未验证版本/);

  // Step 3: Install selected (claude is detected & not configured)
  await ob.goToStep(3);
  doc.querySelector('[data-onboard-action="install-selected"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(net.calls.some((c) => c.method === 'POST' && c.path === '/api/admin/hosts/claude/install'));

  // Step 4: Permissions — NEVER preselects turbo
  await ob.goToStep(4);
  assert.equal(doc.querySelector('[data-onboard-endpoint-tier="codex_cli"]').value, 'ask');
  assert.equal(doc.querySelector('[data-onboard-endpoint-tier="claude_cli"]').value, 'ask');
  doc.querySelector('[data-onboard-action="save-permissions"]').click();
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(ob.currentStep(), 5);
  const putPerm = net.calls.find((c) => c.method === 'PUT' && c.path === '/api/permissions');
  assert.equal(putPerm.body.tiers.codex_cli, 'ask');
  assert.equal(putPerm.body.configured, true);

  // Step 5 -> Step 6 (skippable)
  await ob.goToStep(6);
  assert.equal(doc.querySelector('[data-field="onboard-auto-open"]').checked, true);
  doc.querySelector('[data-onboard-action="finish"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(completed, true);
  assert.equal(ob.isOpen(), false);
  assert.ok(net.calls.some((c) => c.method === 'PUT' && c.path === '/api/admin/app-prefs' && c.body.onboarding_completed === true && c.body.auto_open_at_login === true));

  // Dismiss later test
  await ob.open({startStep: 1});
  doc.querySelector('[data-onboard-action="dismiss-later"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(ob.isOpen(), false);
  assert.ok(net.calls.some((c) => c.method === 'PUT' && c.path === '/api/admin/app-prefs' && c.body.onboarding_dismissed === true));
});

test('Onboarding Step 3 splits App/CLI endpoints, auto-installs on advance, requires TRAE workspace, and filters Step 4 & Step 6', async () => {
  const {createOnboarding} = await importWebModule('onboarding/index.js');
  const {doc} = createMockDocument();
  const configuredHosts = new Set();
  const detailedHealth = () => ({
    schema: 1,
    allow_hook_registration: true,
    hosts: {
      codex: {
        host: 'codex', display_name: 'Codex', installed: true,
        detection: {
          installed: true, app_version: '26.1111.71704', cli_version: '0.156.0',
          endpoints: {
            codex_app: {endpoint: 'codex_app', installed: true, version: '26.1111.71704'},
            codex_cli: {endpoint: 'codex_cli', installed: true, version: '0.156.0'},
          },
        },
        hooks: {configured: configuredHosts.has('codex')},
      },
      claude: {
        host: 'claude', display_name: 'Claude', installed: true,
        detection: {
          installed: true, cli_version: '2.1.245',
          endpoints: {
            claude_app: {endpoint: 'claude_app', installed: false, version: null},
            claude_cli: {endpoint: 'claude_cli', installed: true, version: '2.1.245'},
          },
        },
        hooks: {configured: configuredHosts.has('claude')},
      },
      antigravity: {
        host: 'antigravity', display_name: 'Antigravity', installed: true,
        detection: {
          installed: true, app_version: '2.33.0',
          endpoints: {
            antigravity_app: {endpoint: 'antigravity_app', installed: true, version: '2.33.0'},
            antigravity_cli: {endpoint: 'antigravity_cli', installed: false, version: null},
          },
        },
        hooks: {configured: configuredHosts.has('antigravity')},
      },
      trae: {
        host: 'trae', display_name: 'TRAE', installed: true,
        detection: {
          installed: true, app_version: '3.4.22',
          endpoints: {trae: {endpoint: 'trae', installed: true, version: '3.4.22'}},
        },
        hooks: {configured: configuredHosts.has('trae'), workspaces: 0, native_workspaces: 0},
      },
    },
  });

  let savedPrefs = {onboarding_completed: false, onboarding_dismissed: false, auto_open_at_login: true, enabled_endpoints: null};
  const net = makeFakeNet({
    'GET /api/admin/app-prefs': () => ({app_prefs: savedPrefs}),
    'PUT /api/admin/app-prefs': ({body}) => { savedPrefs = {...savedPrefs, ...body}; return {ok: true, prefs: savedPrefs, ...savedPrefs}; },
    'GET /api/permissions': () => samplePermissions({configured: false}),
    'PUT /api/permissions': ({body}) => ({ok: true, ...samplePermissions({configured: true}), ...body}),
    'GET /api/admin/health': () => detailedHealth(),
    'POST /api/admin/hosts/codex/install': () => { configuredHosts.add('codex'); return {ok: true, host: 'codex'}; },
    'POST /api/admin/hosts/antigravity/install': () => { configuredHosts.add('antigravity'); return {ok: true, host: 'antigravity'}; },
    'POST /api/admin/hosts/trae/install': ({body}) => {
      assert.deepEqual(body, {});
      configuredHosts.add('trae');
      return {ok: true, host: 'trae'};
    },
  });

  const ob = createOnboarding({net, isRelay: false, document: doc});
  await ob.open({startStep: 3});

  // 1. Sub-endpoint preselection matches local detection; installed TRAE is prechecked for one-click global install (no path input!)
  assert.equal(doc.querySelector('[data-onboard-host-check="codex"]').checked, true);
  assert.equal(doc.querySelector('[data-onboard-endpoint-check="codex_app"]').checked, true);
  assert.equal(doc.querySelector('[data-onboard-endpoint-check="codex_cli"]').checked, true);
  assert.equal(doc.querySelector('[data-onboard-endpoint-check="claude_app"]').checked, false);
  assert.equal(doc.querySelector('[data-onboard-endpoint-check="claude_cli"]').checked, true);
  assert.equal(doc.querySelector('[data-onboard-endpoint-check="antigravity_app"]').checked, true);
  assert.equal(doc.querySelector('[data-onboard-endpoint-check="antigravity_cli"]').checked, false);
  assert.equal(doc.querySelector('[data-onboard-host-check="trae"]').checked, true);
  assert.equal(doc.querySelector('[data-field="onboard-trae-workspace"]'), null);

  // 2. Uncheck Claude completely and uncheck Codex CLI; click primary button -> installs Codex, Antigravity, TRAE in one click and auto-advances to Step 4
  const claudeChk = doc.querySelector('[data-onboard-host-check="claude"]');
  claudeChk.checked = false;
  claudeChk.dispatchEvent({type: 'change', target: claudeChk});
  assert.equal(doc.querySelector('[data-onboard-endpoint-check="claude_cli"]').checked, false);

  const codexCliChk = doc.querySelector('[data-onboard-endpoint-check="codex_cli"]');
  codexCliChk.checked = false;
  codexCliChk.dispatchEvent({type: 'change', target: codexCliChk});
  assert.equal(doc.querySelector('[data-onboard-host-check="codex"]').checked, true);

  doc.querySelector('[data-onboard-action="install-selected"]').click();
  await new Promise((r) => setTimeout(r, 30));

  assert.equal(ob.currentStep(), 4);
  assert.ok(net.calls.some((c) => c.path === '/api/admin/hosts/codex/install'));
  assert.ok(net.calls.some((c) => c.path === '/api/admin/hosts/antigravity/install'));
  assert.ok(net.calls.some((c) => c.path === '/api/admin/hosts/trae/install'));
  assert.equal(net.calls.some((c) => c.path === '/api/admin/hosts/claude/install'), false);
  assert.deepEqual(savedPrefs.enabled_endpoints, ['codex_app', 'antigravity_app', 'trae']);

  // 4. Step 4 shows ONLY codex_app, antigravity_app, and trae — NO claude_app, NO claude_cli, NO codex_cli
  assert.ok(doc.querySelector('[data-onboard-endpoint-tier="codex_app"]'));
  assert.equal(doc.querySelector('[data-onboard-endpoint-tier="codex_cli"]'), null);
  assert.equal(doc.querySelector('[data-onboard-endpoint-tier="claude_app"]'), null);
  assert.equal(doc.querySelector('[data-onboard-endpoint-tier="claude_cli"]'), null);
  assert.equal(doc.querySelector('[data-onboard-endpoint-tier="antigravity_cli"]'), null);
  assert.match(doc.body.textContent, /Antigravity 桌面端/);
  assert.match(doc.body.textContent, /TRAE IDE/);

  // 5. Step 6 shows honest installation summary and alerts for still-uninstalled Claude
  await ob.goToStep(6);
  assert.match(doc.body.textContent, /Codex: 已接入/);
  assert.match(doc.body.textContent, /Claude: 未安装/);
  assert.ok(doc.querySelector('[data-onboard-action="back-to-install"]'));
});

// ----- 6. Part D: Strict-CSP PDF Relay Preview & Host-Matrix G5/G7/G12/G15/G16 -----------------------------

test('Relay shell PDF preview renders file card with ZERO <iframe> and blob open/download actions', async () => {
  const {doc} = createMockDocument();
  const ids = ['file-preview-modal', 'file-preview-title', 'file-preview-path', 'file-preview-download', 'file-preview-body', 'file-preview-back'];
  const map = new Map();
  for (const id of ids) {
    const node = doc.createElement(id === 'file-preview-download' ? 'a' : 'div');
    node.id = id;
    map.set(id, node);
  }
  const scope = {
    $: (id) => map.get(id) || null,
    document: doc,
    selected: 's1',
    draft: null,
    history: {state: {}, pushState() {}, back() {}},
    location: {pathname: '/', search: ''},
    AbortController,
    URL: {createObjectURL: () => 'blob:strict-csp-pdf', revokeObjectURL() {}},
    boardPath: (p) => p,
    readJson: async (r) => JSON.parse(await r.text()),
    Tatai: {
      shell: {mode: 'relay', strictCsp: true},
      relay: {mode: 'relay'},
      net: {
        isRelay: true,
        transport: {name: 'relay'},
        request: async (url) => ({
          ok: true,
          status: 200,
          text: async () => JSON.stringify({kind: 'pdf', name: 'spec.pdf', path: '/work/spec.pdf', size: 20480, raw_url: '/api/sessions/s1/file-raw?x=1', download_url: '/api/sessions/s1/file-raw?x=1&download=1'}),
          blob: async () => new Blob(['%PDF-1.7']),
        }),
      },
    },
  };
  vm.createContext(scope);
  vm.runInContext(legacy('file-preview.js'), scope);

  await scope.openFilePreview('/work/spec.pdf', {sessionId: 's1'});
  await new Promise((r) => setTimeout(r, 10));
  const body = map.get('file-preview-body');
  assert.equal(body.querySelectorAll('iframe').length, 0, 'relay shell must NEVER insert an <iframe> for PDF');
  const card = body.querySelector('.preview-pdf-card');
  assert.ok(card, 'PDF info card must render in relay shell');
  const openLink = card.querySelector('a');
  assert.equal(openLink.href, 'blob:strict-csp-pdf');
  assert.equal(openLink.hidden, false);
});

test('G5 Codex draft model/effort, G7 Claude note, G12 Antigravity effort unknown & App draft model, G15 TRAE boundary, G16 isOther question', async () => {
  const {doc} = createMockDocument();
  const controls = new Map();
  const makeCtrl = (id, tag = 'div') => {
    const el = doc.createElement(tag);
    el.id = id;
    controls.set(id, el);
    return el;
  };
  for (const id of [
    'detail-head', 'composer-area', 'detail-title', 'detail-status', 'detail-id', 'detail-usage',
    'open-app', 'copy-screen', 'send', 'settings-toggle', 'settings-summary', 'settings-panel',
    'settings-hint', 'agy-transport-row', 'agy-transport-current', 'agy-transport-switch',
    'prompt', 'photo-picker', 'photo-input', 'followup-state', 'relay-state', 'confirmation-review',
    'confirmation-review-text', 'approval', 'approval-detail', 'approve', 'decline',
    'approval-error', 'question-title', 'confirm-before', 'quote-preview', 'quote-preview-text',
    'model-chips', 'effort-chips', 'new-task-note', 'shell', 'messages', 'question-panel',
    'question-forms', 'question-notice',
  ]) makeCtrl(id, id === 'prompt' ? 'textarea' : id === 'confirm-before' ? 'input' : 'div');
  makeCtrl('model-select', 'select');
  makeCtrl('effort-select', 'select');

  const postedThreads = [];
  const postedQuestions = [];
  const scope = {
    AbortController,
    setTimeout,
    clearTimeout,
    $: (id) => controls.get(id) || null,
    document: doc,
    Option: function Option(text, value) {
      const o = doc.createElement('option');
      o.text = text;
      o.textContent = text;
      o.value = value;
      return o;
    },
    Event: class Event { constructor(type) { this.type = type; } },
    messages: controls.get('messages'),
    optimisticBySession: new Map(),
    conversationScroller: {latest() {}, afterRender() {}},
    tasks: [],
    selected: null,
    draft: null,
    pendingPhotos: [],
    modelCatalog: [
      {id: 'gpt-5.3-codex', name: 'GPT-5.3 Codex', efforts: ['low', 'medium', 'high'], default_effort: 'medium'},
    ],
    antigravityStatus: {transport_mode: 'app', sidecar_connected: true},
    settingsSignature: '',
    chosenModel: '',
    chosenEffort: '',
    busy: false,
    interruptBusy: false,
    interruptNotice: '',
    followup: null,
    questionGroups: [],
    questionSignature: '',
    questionConnected: true,
    questionDrafts: new Map(),
    questionSends: new Map(),
    confirmationBySession: new Map(),
    quote: null,
    newTaskHost: 'claude',
    idPattern: /^[a-f0-9-]{8,}$/i,
    promptDrafts: {load: () => '', save() {}},
    hostIcon: () => doc.createElement('span'),
    localBoard: () => true,
    claudeAppLink: () => '',
    providerName: (p) => ({codex: 'Codex', claude: 'Claude', antigravity: 'Antigravity', trae: 'TRAE'}[p] || p),
    hookQueuedProvider: (p) => p === 'claude' || p === 'antigravity',
    currentApprovalAttempt: () => null,
    selectedProvider: () => null,
    uiText: (_k, fb) => fb,
    newRequestId: () => 'req-g16',
    saveListScroll() {},
    select() {},
    showTask() {},
    schedulePromptResize() {},
    clearPendingPhotos() {},
    renderPendingPhotos() {},
    navigateToTask() {},
    navigateBackToList() {},
    async refresh() {},
    async refreshQuestions() {},
    async refreshMessages() {},
    async awaitNewSession() {},
    readJson: async (r) => JSON.parse(await r.text()),
    async fetch(url, opts = {}) {
      if (url === '/api/threads') {
        postedThreads.push(JSON.parse(opts.body));
        return {ok: true, text: async () => JSON.stringify({ok: true, threadId: '11111111-2222-3333-4444-555555555555'})};
      }
      if (url.includes('/questions')) {
        postedQuestions.push(JSON.parse(opts.body));
        return {ok: true, text: async () => JSON.stringify({ok: true, notice: '已提交'})};
      }
      if (url.startsWith('/api/projects')) return {ok: true, text: async () => '{"projects":[]}'};
      if (url.startsWith('/api/folders')) return {ok: true, text: async () => '{"claudeTrusted":true}'};
      return {ok: true, text: async () => '{}'};
    },
  };
  vm.createContext(scope);
  vm.runInContext(legacy('settings.js', 'composer.js', 'new-task.js', 'outbox.js', 'draft.js', 'draft-composer.js', 'questions.js'), scope);

  // G5: Codex draft unlocks model & effort picker and sends them in POST /api/threads
  scope.draft = {host: 'codex', name: 'Repo', root: '/work/repo', id: 'd1', sending: false, error: '', model: 'gpt-5.3-codex', effort: 'high'};
  scope.renderDraft();
  assert.equal(controls.get('settings-toggle').hidden, false);
  assert.equal(controls.get('model-select').disabled, false);
  assert.equal(controls.get('effort-select').disabled, false);
  controls.get('prompt').value = 'Start codex task';
  await scope.sendDraft();
  assert.equal(postedThreads[0].model, 'gpt-5.3-codex');
  assert.equal(postedThreads[0].effort, 'high');

  // G7: Claude new-task & draft note
  scope.newTaskHost = 'claude';
  scope.renderHostChoice();
  assert.match(controls.get('new-task-note').textContent, /Claude Code 命令行端，可在看板或终端继续/);
  scope.draft = {host: 'claude', name: 'Repo', root: '/work/repo', id: 'd2', sending: false, error: '', trusted: true, model: '', effort: ''};
  scope.renderDraftIntro();
  assert.match(controls.get('messages').textContent, /Claude Code 命令行端，可在看板或终端继续/);

  // G12: Antigravity missing effort displays 「深度未知」 & App draft unlocks model-select and sends model only
  scope.antigravityStatus = {transport_mode: 'cli', sidecar_connected: true};
  scope.renderSettings({provider: 'antigravity', model: 'gemini-4-neon-high', effort: ''});
  assert.match(controls.get('settings-summary').textContent, /深度未知/);
  scope.antigravityStatus = {transport_mode: 'app', sidecar_connected: true};
  scope.draft = {host: 'antigravity', name: 'Repo', root: '/work/repo', id: 'd3', sending: false, error: '', model: 'gemini-4-neon-high', effort: 'high'};
  scope.renderDraft();
  assert.equal(controls.get('model-select').disabled, false);
  assert.equal(controls.get('effort-select').disabled, true);
  controls.get('prompt').value = 'Start agy app task';
  await scope.sendDraft();
  assert.equal(postedThreads[1].model, 'gemini-4-neon-high');
  assert.equal(postedThreads[1].effort, undefined);

  // G15: TRAE composer capability boundary
  scope.draft = null;
  scope.selected = 'trae-1';
  const trae = {session_id: 'trae-1', provider: 'trae', status: 'completed'};
  const send = controls.get('send'), state = controls.get('followup-state');
  scope.renderComposer(trae);
  assert.equal(send.disabled, false);
  assert.equal(send.dataset.mode, 'send');
  assert.match(state.textContent, /追问将在 TRAE 原对话中执行/);
  assert.equal(controls.get('model-select').disabled, true);
  assert.equal(controls.get('effort-select').disabled, true);

  scope.followup = {status: 'completed', confirmation_pending: true};
  scope.renderComposer(trae);
  assert.equal(send.disabled, true);
  assert.equal(controls.get('confirmation-review').hidden, false);
  scope.followup = {status: 'waiting_session', notice: '等待原生通道投递'};
  scope.renderComposer(trae);
  assert.equal(send.disabled, true);
  assert.equal(state.textContent, '等待原生通道投递');
  scope.followup = {status: 'failed', error: '原对话离线'};
  scope.renderComposer(trae);
  assert.equal(send.disabled, false);
  assert.equal(state.textContent, '原对话离线');
  scope.renderComposer({...trae, status: 'running'});
  assert.equal(send.dataset.mode, 'interrupt');
  assert.equal(send.disabled, false);
  assert.equal(send.textContent, '停止');
  scope.followup = null;

  // G16: Question card isOther validation, custom focus, submission, and autoResolutionMs deadline hint
  scope.questionGroups = [{
    kind: 'antigravity',
    id: 'q-g16',
    turn_id: 't-1',
    autoResolutionMs: 120000,
    questions: [{
      id: 'q0',
      question: '请选择数据库',
      options: [{label: 'SQLite'}, {label: '其他方案', isOther: true}],
    }],
  }];
  scope.questionSignature = '';
  scope.renderQuestions();
  const form = controls.get('question-forms').children[0];
  assert.match(form.textContent, /自动超时处理.*2 分钟/);
  const field = form.children[0];
  const otherRadio = field.children[2].children[0];
  const customInput = field.children[3];
  assert.equal(otherRadio.dataset.isOther, 'true');
  otherRadio.checked = true;
  otherRadio.dispatchEvent({type: 'change', target: otherRadio});
  assert.equal(customInput.focused, true);

  // Submitting with isOther selected but empty custom text must be blocked!
  await form.dispatchEvent({type: 'submit', preventDefault() {}});
  assert.equal(postedQuestions.length, 0);
  assert.match(form.textContent, /请填写自定义回答/);

  // Fill custom text and submit -> submits custom text instead of literal "其他方案"
  customInput.value = 'DuckDB';
  customInput.dispatchEvent({type: 'input', target: customInput});
  await form.dispatchEvent({type: 'submit', preventDefault() {}});
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(postedQuestions.length, 1);
  assert.equal(postedQuestions[0].answers.q0, 'DuckDB');
});

test('Feishu settings tab defaults to shared official Tower bot mode (6-digit bind code, email bind card, unbind)', async () => {
  const {createSettings} = await importWebModule('settings/index.js');
  const {doc} = createMockDocument();
  let sharedBound = false;
  const net = makeFakeNet({
    'GET /api/feishu/settings': () => ({
      enabled: false,
      mode: 'shared',
      domain: 'feishu',
      app_id: '',
      app_secret_set: false,
      recipient: null,
      allowed_operators: [],
      categories: {completion: true, approval: true, question: true, error: true},
      endpoints: null,
      projects: null,
    }),
    'GET /api/feishu/status': () => ({
      enabled: sharedBound,
      mode: 'shared',
      connection_state: sharedBound ? 'connected' : 'idle',
      shared_bound: sharedBound,
      shared_open_id: sharedBound ? 'ou_shared_me' : '',
      shared_bot_name: 'Tower',
      setup_steps: [],
    }),
    'POST /api/feishu/bind-code': () => ({
      status: 200,
      data: {
        ok: true,
        code: '618902',
        bot_name: 'Tower',
        status: {enabled: true, mode: 'shared', connection_state: 'connected', shared_bound: false, shared_bot_name: 'Tower', pending_bind_code: '618902'},
      },
    }),
    'POST /api/feishu/bind-target': ({body}) => {
      assert.equal(body.type, 'email');
      assert.equal(body.id, 'user@company.com');
      sharedBound = true;
      return {
        status: 200,
        data: {
          ok: true,
          message_id: 'om_bind_1',
          status: {enabled: true, mode: 'shared', connection_state: 'connected', shared_bound: true, shared_open_id: 'ou_shared_me', shared_bot_name: 'Tower'},
        },
      };
    },
    'POST /api/feishu/unbind': () => {
      sharedBound = false;
      return {
        status: 200,
        data: {
          ok: true,
          status: {enabled: true, mode: 'shared', connection_state: 'connected', shared_bound: false, shared_open_id: '', shared_bot_name: 'Tower'},
        },
      };
    },
  });

  const settings = createSettings({
    net,
    isRelay: false,
    document: doc,
    setIntervalFn: () => 1,
    clearIntervalFn: () => {},
  });

  await settings.open('feishu');
  assert.match(doc.body.textContent, /官方 Tower 机器人（推荐）/);
  assert.equal(doc.querySelector('[data-field="feishu-app-id"]'), null);

  doc.querySelector('[data-action="feishu-bind-code"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(doc.querySelector('[data-bind-code="618902"]').textContent, '618 902');

  const emailInput = doc.querySelector('[data-field="feishu-shared-target-id"]');
  emailInput.value = 'user@company.com';
  emailInput.dispatchEvent({type: 'input', target: emailInput});
  doc.querySelector('[data-action="feishu-bind-target"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.match(doc.body.textContent, /已绑定 · ou_shared_me/);

  doc.querySelector('[data-action="feishu-unbind"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.match(doc.body.textContent, /尚未绑定/);
  settings.close();
});

test('Teams settings tab supports interactive editing/saving and never flickers or clobbers edits on SSE refresh', async () => {
  const {createSettings} = await importWebModule('settings/index.js');
  const {doc} = createMockDocument();

  let serverPresets = [
    {
      id: 'fast-dev',
      name: '日常快研组',
      description: 'desc',
      mode: 'pipeline',
      coordinator_role: 'coder',
      max_hops: 6,
      max_revisions: 2,
      roles: [
        {
          id: 'coder',
          mention: 'coder',
          name: '编码工程师',
          color: '#2563eb',
          host: 'antigravity',
          harness: 'auto',
          model: 'gemini-4-carbon-high',
          effort: 'high',
          permission_mode: 'write',
          can_delegate: true,
          review_gate: false,
          pause_after: false,
          prompt: '负责编码',
        },
      ],
    },
  ];
  let savedPayloads = [];

  const net = makeFakeNet({
    'GET /api/teams/catalog': () => ({
      presets: serverPresets,
      roles: serverPresets[0].roles,
      host_hints: {antigravity: {label: 'Antigravity', brain_strengths: '长上下文', harness_strengths: '直连'}},
    }),
    'PUT /api/teams/catalog': ({body}) => {
      savedPayloads.push(body);
      serverPresets = body.presets;
      return {ok: true, presets: serverPresets, roles: body.roles || []};
    },
  });

  const settings = createSettings({
    net,
    isRelay: true,
    document: doc,
    setIntervalFn: () => 1,
    clearIntervalFn: () => {},
  });

  await settings.open('teams');
  const panelBefore = doc.querySelector('[data-tab-panel="teams"]');
  const firstChildBefore = panelBefore.children[0];
  const limitLabel = (labelText) => panelBefore.querySelectorAll('label').find(
    (label) => label.textContent === labelText,
  );
  const limitField = (labelText) => limitLabel(labelText).querySelector('input');
  const cycleField = () => limitField('连续无进展熔断上限（0=不限）');
  const hopsLabel = '非产出波次预算（有效产出免扣）';
  assert.equal(limitLabel(hopsLabel).title, '有实际产出的推进波次不计入该预算；仅失败、空写或返修波次扣减，1–40 波');
  assert.equal(limitField(hopsLabel).min, '1');
  assert.equal(limitField(hopsLabel).max, '40');
  assert.equal(cycleField().value, '3');

  // Silent SSE refresh when server data is unchanged MUST NOT rebuild DOM (zero flicker)
  await settings.open('teams');
  assert.equal(panelBefore.children[0], firstChildBefore);
  assert.equal(doc.body.textContent.includes('正在读取多 Agent 编队配置'), false);

  const routeEditor = () => panelBefore.querySelectorAll('fieldset')
    .find((element) => element.dataset.researchRouteEditor === '1');
  assert.equal(routeEditor(), undefined);
  const teamMode = panelBefore.querySelectorAll('label')
    .find((label) => label.querySelector('.tm-field-label')?.textContent === '协作流转模式')
    .querySelector('select');
  teamMode.value = 'dynamic';
  teamMode.dispatchEvent('change');
  assert.ok(routeEditor());
  const routeField = (key) => routeEditor().querySelectorAll('select')
    .concat(routeEditor().querySelectorAll('input'))
    .find((element) => element.name === 'research-route-' + key);
  const setRoute = (key, value, event = 'change') => {
    const input = routeField(key);
    input.value = value;
    input.dispatchEvent(event);
  };
  setRoute('mode', 'custom');
  setRoute('host', 'codex');
  setRoute('harness', 'cli');
  setRoute('model', 'gpt-6.2-sol', 'input');
  setRoute('effort', 'high');

  // Add a blank role via interactive button (`opts.on.click`)
  doc.querySelector('[data-action="add-blank-role"]').click();
  assert.match(doc.body.textContent, /保存全部编队配置 \*/);

  // While dirty, silent refresh MUST NOT wipe user's unsaved new role
  await settings.open('teams');
  assert.match(doc.body.textContent, /自定义角色 2/);

  // Save persists to PUT /api/teams/catalog and shows success notice
  doc.querySelector('[data-action="save-teams-catalog"]').click();
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(savedPayloads.length, 1);
  assert.equal(savedPayloads[0].presets[0].roles.length, 2);
  assert.deepEqual(savedPayloads[0].presets[0].research_route, {
    mode: 'custom', host: 'codex', harness: 'cli', model: 'gpt-6.2-sol', effort: 'high',
  });
  assert.match(doc.body.textContent, /编队配置已保存/);

  doc.querySelector('[data-action="new-team-preset"]').click();
  assert.equal(cycleField().value, '3');
  const cycles = cycleField();
  cycles.value = '0';
  cycles.dispatchEvent('input');
  doc.querySelector('[data-action="save-teams-catalog"]').click();
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(savedPayloads[1].presets.at(-1).max_role_cycles, 0);
  assert.deepEqual(savedPayloads[1].presets.at(-1).research_route, {
    mode: 'role', host: 'antigravity', harness: 'auto', model: '', effort: 'medium',
  });

  for (const blank of ['', '   ']) {
    const cycle = cycleField();
    const hops = limitField(hopsLabel);
    cycle.value = '0';
    cycle.dispatchEvent('input');
    hops.value = '9';
    hops.dispatchEvent('input');
    cycle.value = blank;
    cycle.dispatchEvent('input');
    hops.value = blank;
    hops.dispatchEvent('input');
    const previousSaveCount = savedPayloads.length;
    doc.querySelector('[data-action="save-teams-catalog"]').click();
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(savedPayloads.length, previousSaveCount + 1);
    assert.equal(savedPayloads.at(-1).presets.at(-1).max_role_cycles, 3);
    assert.equal(savedPayloads.at(-1).presets.at(-1).max_hops, 20);
  }
  settings.close();
});

test('Remote settings tab never resets unsaved enable toggle/slug/PIN on SSE refresh, in-flight race, or live status poll', async () => {
  const {createSettings} = await importWebModule('settings/index.js');
  const {doc} = createMockDocument();

  let serverSettings = {
    enabled: false,
    relay_url: 'https://jofun.net/tower',
    custom_slug: '',
    access_pin: '',
    agent_name: 'JinGangs-Mac-Mini.local',
    allow_folder_browse: true,
    allow_global_settings: false,
    confirmation_timeout: 120,
  };
  let serverStatus = {enabled: false, state: 'disabled', message: ''};
  let serverDevices = [];
  let holdNextSettingsFetch = false;
  let releaseHeldSettingsFetch = null;
  const pollCallbacks = [];

  const net = makeFakeNet({
    'GET /api/remote/status': () => ({...serverStatus}),
    'GET /api/remote/settings': async () => {
      if (holdNextSettingsFetch) {
        holdNextSettingsFetch = false;
        await new Promise((resolve) => { releaseHeldSettingsFetch = resolve; });
      }
      return {...serverSettings};
    },
    'PUT /api/remote/settings': ({body}) => {
      serverSettings = {...serverSettings, ...body};
      serverStatus = {
        enabled: body.enabled,
        state: body.enabled ? 'connecting' : 'disabled',
        slug_status: 'ok',
        access_url: body.custom_slug ? `https://jofun.net/tower/${body.custom_slug}` : '',
      };
      return {ok: true, settings: {...serverSettings}, status: {...serverStatus}};
    },
    'GET /api/remote/devices': () => ({devices: serverDevices}),
    'GET /api/remote/pairing/requests': () => ({requests: []}),
    'GET /api/shares': () => ({shares: []}),
  });

  const settings = createSettings({
    net,
    isRelay: false,
    document: doc,
    setIntervalFn: (fn) => {
      pollCallbacks.push(fn);
      return pollCallbacks.length;
    },
    clearIntervalFn: () => {},
  });

  await settings.open('remote');
  const enableBox0 = doc.querySelector('[data-field="remote-enabled"]');
  assert.equal(enableBox0.checked, false);
  assert.equal(doc.querySelector('[data-field="custom-slug"]').value, '');

  // 1. In-flight refresh race: SSE refresh begins while form is clean; user toggles enable BEFORE fetch returns
  holdNextSettingsFetch = true;
  const inFlightRefresh = settings.refreshActive();
  const enableBox1 = doc.querySelector('[data-field="remote-enabled"]');
  enableBox1.checked = true;
  enableBox1.dispatchEvent({type: 'change', target: enableBox1});
  assert.equal(doc.querySelector('[data-field="remote-enabled"]').checked, true);
  const generatedSlug = doc.querySelector('[data-field="custom-slug"]').value;
  assert.ok(generatedSlug.length >= 2, 'checking enable should keep generated default slug');
  assert.equal(typeof releaseHeldSettingsFetch, 'function');
  releaseHeldSettingsFetch();
  await inFlightRefresh;
  assert.equal(doc.querySelector('[data-field="remote-enabled"]').checked, true, 'in-flight SSE refresh must not uncheck remote-enabled');
  assert.equal(doc.querySelector('[data-field="custom-slug"]').value, generatedSlug, 'in-flight SSE refresh must not wipe custom-slug');

  // 2. User clears generated slug (even while unfocused) -> SSE refresh must still preserve checked state and empty slug
  const slugInput = doc.querySelector('[data-field="custom-slug"]');
  slugInput.value = '';
  slugInput.dispatchEvent({type: 'input', target: slugInput});
  assert.match(doc.body.textContent, /完整地址：https:\/\/jofun\.net\/tower\/<你的后缀>/);
  await settings.open('remote');
  assert.equal(doc.querySelector('[data-field="remote-enabled"]').checked, true, 'SSE refresh must keep remote-enabled checked even before slug is filled');
  assert.equal(doc.querySelector('[data-field="custom-slug"]').value, '', 'SSE refresh must preserve user-cleared slug');

  // 2b. User focuses slug input, types custom slug and PIN, then another SSE refresh arrives
  slugInput.focus();
  slugInput.value = 'my-mini';
  slugInput.dispatchEvent({type: 'input', target: slugInput});
  assert.match(doc.body.textContent, /完整地址：https:\/\/jofun\.net\/tower\/my-mini/);
  const pinInput = doc.querySelector('[data-field="access-pin"]');
  pinInput.value = '168888';
  pinInput.dispatchEvent({type: 'input', target: pinInput});

  // Explicit controller refresh (same path as SSE refreshActive after throttle window)
  await settings.open('remote');
  assert.equal(doc.querySelector('[data-field="remote-enabled"]').checked, true, 'SSE refresh must keep remote-enabled checked');
  assert.equal(doc.querySelector('[data-field="custom-slug"]'), slugInput, 'SSE refresh must not rebuild DOM or steal focus while typing');
  assert.equal(doc.querySelector('[data-field="custom-slug"]').value, 'my-mini');
  assert.equal(doc.querySelector('[data-field="access-pin"]').value, '168888');

  // 3. Even when live status changes while input is focused, 4s poll must not destroy the focused input mid-typing
  serverStatus = {enabled: false, state: 'offline', message: '状态变化'};
  assert.ok(pollCallbacks.length > 0);
  await pollCallbacks[pollCallbacks.length - 1]();
  assert.equal(doc.querySelector('[data-field="custom-slug"]'), slugInput, '4s status poll must not blur active input');
  assert.equal(doc.querySelector('[data-field="remote-enabled"]').checked, true);

  // Blur input -> next poll flushes the deferred live status update while preserving unsaved form edits
  slugInput.blur();
  await pollCallbacks[pollCallbacks.length - 1]();
  assert.match(doc.body.textContent, /连接断开/);
  assert.equal(doc.querySelector('[data-field="remote-enabled"]').checked, true);
  assert.equal(doc.querySelector('[data-field="custom-slug"]').value, 'my-mini');
  assert.equal(doc.querySelector('[data-field="access-pin"]').value, '168888');

  // 4. Saving persists user edits, and subsequent server status/device updates render normally
  doc.querySelector('[data-action="save-remote-settings"]').click();
  await new Promise((r) => setTimeout(r, 15));
  assert.equal(serverSettings.enabled, true);
  assert.equal(serverSettings.custom_slug, 'my-mini');
  assert.equal(serverSettings.access_pin, '168888');

  serverStatus = {enabled: true, state: 'online', slug_status: 'ok', access_url: 'https://jofun.net/tower/my-mini'};
  serverDevices = [{device_id: 'dev-9', name: 'iPhone 17', paired_at: 1700000000, last_seen: 1700000100, online: true}];
  await settings.open('remote');
  assert.match(doc.body.textContent, /已连接中继/);
  assert.match(doc.body.textContent, /iPhone 17/);

  settings.close();
});

test('Final Gate editor defaults effort to low with 4 effort options and concise hint', async () => {
  const {defaultFinalGate, renderFinalGateEditor} = await importWebModule('settings/final-gate.js');
  const {doc} = createMockDocument();
  assert.equal(defaultFinalGate().effort, 'low');
  assert.equal(defaultFinalGate().max_rejections, 1);

  const team = {final_gate: {}};
  let changed = 0;
  const editor = renderFinalGateEditor(doc, team, () => { changed += 1; });
  const effortSelect = editor.querySelectorAll('select').find((el) => el.name === 'final-gate-effort');
  assert.ok(effortSelect);
  assert.equal(effortSelect.value, 'low');
  assert.deepEqual(
    effortSelect.options.map((opt) => [opt.value, opt.textContent]),
    [['low', '低（推荐）'], ['medium', '中'], ['high', '高'], ['xhigh', '超高']],
  );
  assert.equal(
    editor.querySelector('.tm-static-hint').textContent,
    '主控结单前，以独立只读命令行核对核心需求是否漏做及终态结果是否达标。仅实质缺口触发自动返修；纯口径或人工前置提醒直接放行并附在回复下方。',
  );
  effortSelect.value = 'xhigh';
  effortSelect.dispatchEvent({type: 'change', target: effortSelect});
  assert.equal(changed, 1);
  assert.equal(team.final_gate.effort, 'xhigh');
});

test('Research route editor enables custom fields and retains persisted options', async () => {
  const {defaultResearchRoute, normalizeResearchRoute, renderResearchRouteEditor} = await importWebModule('settings/research-route.js');
  const {doc} = createMockDocument();
  const team = {research_route: {...defaultResearchRoute(), host: 'claude', effort: 'max'}};
  let changed = 0;
  const editor = renderResearchRouteEditor(doc, team, () => { changed += 1; });
  const field = (key) => editor.querySelectorAll('select').concat(editor.querySelectorAll('input'))
    .find((element) => element.name === 'research-route-' + key);
  const details = ['host', 'harness', 'model', 'effort'].map(field);
  assert.ok(details.every((input) => input.disabled));
  assert.deepEqual(field('host').options.map((option) => option.value), ['antigravity', 'codex', 'claude']);
  assert.equal(field('host').value, 'claude');
  assert.equal(field('effort').value, 'max');

  const mode = field('mode');
  mode.value = 'custom';
  mode.dispatchEvent('change');
  assert.ok(details.every((input) => !input.disabled));
  assert.deepEqual(team.research_route, {...defaultResearchRoute(), mode: 'custom', host: 'claude', effort: 'max'});
  assert.equal(field('model').maxLength, 120);
  field('model').value = '  my-model  ';
  field('model').dispatchEvent('input');
  assert.equal(team.research_route.model, 'my-model');

  mode.value = 'role';
  mode.dispatchEvent('change');
  assert.ok(details.every((input) => input.disabled));
  assert.equal(team.research_route.mode, 'role');
  assert.equal(team.research_route.model, 'my-model');
  assert.equal(changed, 3);
  assert.deepEqual(normalizeResearchRoute({mode: 'invalid', harness: 'invalid', model: 42, effort: 'invalid'}), defaultResearchRoute());
  assert.equal(normalizeResearchRoute({model: 'a'.repeat(121)}).model.length, 120);
});

test('About tab renders signed OTA auto-update controls, toggle, check, apply, and HTTPS-only shell installer link', async () => {
  const {createAboutTab} = await importWebModule('settings/about-tab.js');
  const {doc} = createMockDocument();
  let updateState = {
    ok: true,
    channel: 'stable',
    state: 'up_to_date',
    auto_update_enabled: true,
    current_version: '1.0.0',
    latest_version: '1.0.0',
    ready_to_apply: false,
    shell_upgrade_required: false,
    dmg_url: '',
    latest_notes: '',
    busy_reason: null,
    error: null,
  };
  const net = makeFakeNet({
    'GET /api/admin/app-prefs': () => ({auto_open_at_login: true}),
    'GET /api/admin/health': () => ({runtime: {version: '1.0.0', content_hash: 'abcdef1234567890', license: 'Apache-2.0'}}),
    'GET /api/admin/update': () => updateState,
    'PUT /api/admin/update/settings': (req) => {
      updateState = {...updateState, auto_update_enabled: req.body.auto_update_enabled};
      return updateState;
    },
    'POST /api/admin/update/check': () => {
      updateState = {
        ...updateState,
        state: 'ready_to_apply',
        latest_version: '1.2.0',
        latest_notes: '修复多设备协同同步',
        ready_to_apply: true,
      };
      return updateState;
    },
    'POST /api/admin/update/apply': () => {
      updateState = {...updateState, state: 'restarting', ready_to_apply: false};
      return updateState;
    },
  });

  const container = doc.createElement('div');
  doc.body.append(container);
  const tab = createAboutTab({net, doc, isRelay: false});
  await tab.mount(container);

  assert.match(container.textContent, /自动更新（stable）/);
  assert.match(container.textContent, /已是最新/);

  // Toggle auto-update OFF
  const toggle = container.querySelector('[data-field="auto-update-enabled"]');
  assert.equal(toggle.checked, true);
  toggle.checked = false;
  toggle.dispatchEvent({type: 'change', target: toggle});
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(net.calls.some((c) => c.method === 'PUT' && c.path === '/api/admin/update/settings' && c.body.auto_update_enabled === false));

  // Trigger manual check -> shows ready_to_apply and apply button
  container.querySelector('[data-action="check-runtime-update"]').click();
  await new Promise((r) => setTimeout(r, 10));
  assert.match(container.textContent, /修复多设备协同同步/);
  const applyBtn = container.querySelector('[data-action="apply-runtime-update"]');
  assert.ok(applyBtn);
  applyBtn.click();
  await new Promise((r) => setTimeout(r, 10));
  assert.ok(net.calls.some((c) => c.method === 'POST' && c.path === '/api/admin/update/apply'));
  assert.match(container.textContent, /正在重启生效/);

  // Shell upgrade required renders HTTPS link only (rejects javascript: URLs)
  updateState = {
    ...updateState,
    state: 'shell_upgrade_required',
    shell_upgrade_required: true,
    shell_version: '1.0.0',
    min_shell_version: '2.0.0',
    dmg_url: 'javascript:alert(1)',
  };
  await tab.refresh();
  assert.equal(container.querySelector('[data-action="download-shell-installer"]'), null);
  updateState = {...updateState, dmg_url: 'https://jofun.net/tower/releases/Tower-2.0.0.dmg'};
  await tab.refresh();
  const link = container.querySelector('[data-action="download-shell-installer"]');
  assert.ok(link);
  assert.equal(link.getAttribute('href'), 'https://jofun.net/tower/releases/Tower-2.0.0.dmg');
});
