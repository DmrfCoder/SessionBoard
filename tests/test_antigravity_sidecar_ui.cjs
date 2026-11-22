const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {test} = require('node:test');

const html = fs.readFileSync(process.env.DASHBOARD_HTML || 'assets/dashboard.html', 'utf8');
function section(start, end) {
  const a = html.indexOf(start), b = html.indexOf(end, a);
  assert.ok(a >= 0 && b > a, `Missing slice: ${start} -> ${end}`);
  return html.slice(a, b);
}

const code = [
  section('  async function fetchBoardJson(', '  const $=id=>'),
  section('  const CLAUDE_MODELS=', '  $(\'model-select\').addEventListener('),
  section('  function providerName(', '  // Running:'),
  section('  function claudeSettings(', '  function applyCachedConversation('),
  section('  async function readJson(', '  function newDraftId('),
  section('  let approvalAttempt=null;', '  async function decide('),
  section('  function renderDraft(', '  async function draftTarget('),
].join('\n');

function node(tag) {
  return {
    tag, children: [], dataset: {}, className: '', textContent: '', value: '', title: '',
    hidden: false, disabled: false, checked: false, placeholder: '',
    classList: {
      classes: new Set(),
      add(c) { this.classes.add(c); },
      remove(c) { this.classes.delete(c); },
      toggle(c, on) { if (on === undefined ? !this.classes.has(c) : on) this.classes.add(c); else this.classes.delete(c); },
    },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    addEventListener() {}, setAttribute() {},
  };
}

class FakeOption {
  constructor(text, value) {
    this.tag = 'option';
    this.text = text;
    this.value = value;
  }
}

function makeFixture({provider = 'antigravity', antigravityStatus = {transport_mode: 'app', sidecar_connected: false}, taskExtra = {}, draft = null} = {}) {
  const controls = new Map();
  const requests = [];
  const bodyClasses = new Set();
  const task = {
    session_id: 'agy-app-1',
    native_session_id: 'a1b2c3d4-0000-4000-8000-000000000001',
    provider,
    status: 'completed',
    model: 'gemini-4-pro',
    ...taskExtra,
  };
  let refreshed = 0;
  let shown = 0;
  const scope = {
    AbortController, setTimeout, clearTimeout, Option: FakeOption, Event: class Event { constructor(t) { this.type = t; } },
    location: {hostname: '127.0.0.1'},
    boardBase: '', selected: draft ? null : 'agy-app-1', draft, quote: null,
    tasks: [task], followup: null, busy: false, interruptBusy: false, pendingPhotos: [],
    antigravityStatus, transportSwitching: false,
    interruptNotice: '', chosenModel: '', chosenEffort: '', settingsSignature: '', modelCatalog: [],
    confirmationBySession: new Map(), optimisticBySession: new Map(), questionGroups: [],
    document: {
      body: {
        classList: {
          toggle(c, on) { if (on) bodyClasses.add(c); else bodyClasses.delete(c); },
          has: c => bodyClasses.has(c),
        },
      },
      createElement: node,
      createTextNode: text => ({tag: '#text', textContent: text}),
    },
    hostIcon: () => node('icon'),
    $: id => { if (!controls.has(id)) controls.set(id, node('control')); return controls.get(id); },
    renderDraftIntro() {},
    showTask() { shown++; scope.renderComposer(task); },
    async refresh() { refreshed++; },
    fetch: async (url, options = {}) => {
      requests.push([url, options]);
      const parsed = options.body ? JSON.parse(options.body) : {};
      const nextMode = parsed.mode || 'cli';
      const reply = {
        ok: true,
        mode: nextMode,
        antigravity: {
          transport_mode: nextMode,
          transport: nextMode === 'app' ? 'app+hooks' : 'cli+hooks',
          sidecar_connected: true,
        },
      };
      return {ok: true, status: 200, text: async () => JSON.stringify(reply)};
    },
  };
  vm.createContext(scope);
  vm.runInContext(code, scope);
  return {scope, task, controls, requests, refreshed: () => refreshed, shown: () => shown};
}

test('Antigravity App mode renders bridge status, disables model/effort, and keeps settings toggle enabled', () => {
  assert.match(html, /id="agy-transport-row"/);
  assert.match(html, /id="agy-transport-switch"/);

  // Disconnected Sidecar
  const fOff = makeFixture({antigravityStatus: {transport_mode: 'app', sidecar_connected: false}});
  fOff.scope.renderComposer(fOff.task);
  assert.equal(fOff.controls.get('relay-state').textContent, 'Antigravity · 需在 App 启用桥接');
  assert.equal(fOff.controls.get('relay-state').className, 'relay-state disconnected');
  assert.equal(fOff.controls.get('settings-toggle').hidden, false);
  assert.equal(fOff.controls.get('settings-toggle').disabled, false);
  assert.equal(fOff.controls.get('model-select').disabled, true);
  assert.equal(fOff.controls.get('effort-select').disabled, true);
  assert.match(fOff.controls.get('model-select').title, /App 原会话直连模式沿用桌面端当前模型/);
  assert.equal(fOff.controls.get('agy-transport-row').hidden, false);
  assert.equal(fOff.controls.get('agy-transport-current').textContent, '当前通道：App 原会话直连');
  assert.equal(fOff.controls.get('agy-transport-switch').textContent, '切换为本机 Turbo CLI');
  assert.equal(fOff.controls.get('prompt').placeholder, '输入消息，直接在 Antigravity 桌面端原会话继续…');
  assert.match(fOff.scope.antigravityStateText(fOff.task), /SessionBoard App Bridge/);

  // Connected Sidecar
  const fOn = makeFixture({antigravityStatus: {transport_mode: 'app', sidecar_connected: true}});
  fOn.scope.renderComposer(fOn.task);
  assert.equal(fOn.controls.get('relay-state').textContent, 'Antigravity · App 原会话直连就绪');
  assert.equal(fOn.controls.get('relay-state').className, 'relay-state connected');
  assert.equal(fOn.scope.antigravityStateText(fOn.task), '');

  fOn.scope.followup = {status: 'running'};
  assert.equal(fOn.scope.antigravityStateText(fOn.task), '追问正在 Antigravity 桌面端原会话执行…');
  fOn.scope.followup = {status: 'waiting_session'};
  assert.equal(fOn.scope.antigravityStateText(fOn.task), '已排队：Antigravity 当前这一轮结束时自动在原会话继续。');

  // Non-Antigravity hosts hide the transport row
  const fClaude = makeFixture({provider: 'claude', antigravityStatus: {transport_mode: 'app', sidecar_connected: true}});
  fClaude.scope.renderComposer(fClaude.task);
  assert.equal(fClaude.controls.get('agy-transport-row').hidden, true);
});

test('Switching Antigravity transport mode toggles between App and Turbo CLI and updates composer/draft controls', async () => {
  const f = makeFixture({antigravityStatus: {transport_mode: 'app', sidecar_connected: true}});
  f.scope.renderComposer(f.task);
  assert.equal(f.controls.get('model-select').disabled, true);

  await f.scope.switchAntigravityTransport('cli');
  assert.equal(f.requests.length, 1);
  assert.equal(f.requests[0][0], '/api/antigravity-transport');
  assert.deepEqual(JSON.parse(f.requests[0][1].body), {mode: 'cli'});
  assert.equal(f.refreshed(), 1);
  assert.equal(f.controls.get('relay-state').textContent, 'Antigravity · Turbo CLI 就绪');
  assert.equal(f.controls.get('model-select').disabled, false);
  assert.equal(f.controls.get('effort-select').disabled, false);
  assert.equal(f.controls.get('agy-transport-current').textContent, '当前通道：本机 Turbo CLI');
  assert.equal(f.controls.get('agy-transport-switch').textContent, '切换为 App 原会话直连');

  await f.scope.switchAntigravityTransport('app');
  assert.equal(f.controls.get('relay-state').textContent, 'Antigravity · App 原会话直连就绪');
  assert.equal(f.controls.get('model-select').disabled, true);
  assert.equal(f.controls.get('effort-select').disabled, true);

  // Draft composer disables model/effort in Antigravity app mode and unlocks in cli mode
  const fDraft = makeFixture({
    antigravityStatus: {transport_mode: 'app', sidecar_connected: true},
    draft: {host: 'antigravity', name: 'Demo', root: '/work/demo', sending: false, error: '', model: '', effort: ''},
  });
  fDraft.scope.renderDraft();
  assert.equal(fDraft.controls.get('agy-transport-row').hidden, false);
  assert.equal(fDraft.controls.get('settings-toggle').hidden, false);
  assert.equal(fDraft.controls.get('model-select').disabled, true);
  assert.equal(fDraft.controls.get('effort-select').disabled, true);

  await fDraft.scope.switchAntigravityTransport('cli');
  assert.equal(fDraft.controls.get('model-select').disabled, false);
  assert.equal(fDraft.controls.get('effort-select').disabled, false);
});
