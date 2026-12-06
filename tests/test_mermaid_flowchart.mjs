import assert from 'node:assert/strict';
import test from 'node:test';
import { createMermaidRenderer, detectMermaidDiagram, MAX_SOURCE_LENGTH } from '../web/src/mermaid/index.js';
import { createMermaidSandboxClient } from '../web/src/mermaid/sandbox-client.js';

const FLOW = 'flowchart LR\nA --> B';
const SEQUENCE = 'sequenceDiagram\nAlice->>Bob: 你好';
const SVG = '<svg xmlns="http://www.w3.org/2000/svg"><text>你好</text></svg>';
const image = { ok: true, svg: SVG, width: 960, height: 320 };
const dataUrl = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(SVG);

const diagrams = [
  ['flowchart LR', 'flowchart', '流程图'], ['graph; A --> B', 'flowchart', '流程图'],
  ['sequenceDiagram', 'sequence', '时序图'], ['stateDiagram', 'state', '状态图'],
  ['stateDiagram-v2', 'state', '状态图'], ['classDiagram', 'class', '类图'],
  ['erDiagram', 'er', 'ER 图'], ['gantt', 'gantt', '甘特图'], ['mindmap', 'mindmap', '思维导图'],
  ['pie title 开销', 'pie', '饼图'], ['xychart-beta', 'xychart', '统计图'], ['xychart', 'xychart', '统计图'],
  ['gitGraph', 'gitGraph', 'Git 分支图'], ['timeline', 'timeline', '时间轴'], ['journey', 'journey', '用户旅程图'],
  ['quadrantChart', 'quadrantChart', '四象限图'], ['sankey-beta', 'sankey', '桑基图'],
  ['C4Context', 'c4', '图表'], ['C4Deployment', 'c4', '图表'], ['block-beta', 'block', '图表'],
  ['architecture-beta', 'architecture', '图表'], ['requirementDiagram', 'requirement', '图表'],
  ['kanban', 'kanban', '图表'], ['packet-beta', 'packet', '图表'], ['radar-beta', 'radar', '图表'],
  ['treemap-beta', 'treemap', '图表'], ['zenuml', 'zenuml', '图表'], ['treeView-beta', 'treeView', '图表'],
];

test('detects Mermaid headers after leading comments, frontmatter, and quoted directives', () => {
  for (const [header, type, label] of diagrams) {
    const prefix = '\ufeff \n%% note\r\n---\r\ntitle: 测试\r\n---\r\n' +
      '%%{init: {"note": "}%% is quoted", "quote": "hello \\"world\\""}}%%\n%% another note\n';
    assert.deepEqual(detectMermaidDiagram(prefix + header), { type, label }, header);
    assert.deepEqual(detectMermaidDiagram(header), { type, label });
  }
  for (const source of ['', null, 123, 'A --> B', 'flowchartish', 'graph-not-a-type', '%% note',
    '%%{init: {"theme":"base"}\nflowchart', '---\nmissing terminator\nsequenceDiagram']) {
    assert.equal(detectMermaidDiagram(source), null, String(source));
  }
  assert.deepEqual(detectMermaidDiagram('---\n---\nflowchart TD'), { type: 'flowchart', label: '流程图' });
});

test('injected renderer provides synchronous LRU hits and bounds supported source length', () => {
  let renders = 0;
  const renderer = createMermaidRenderer({ maxEntries: 2, renderSvg: (_, opts) => {
    if (opts) assert.equal(opts.theme, 'light');
    renders++;
    return image;
  } });
  assert.equal(MAX_SOURCE_LENGTH, 40000);
  assert.equal(renderer.isSupported(FLOW.padEnd(MAX_SOURCE_LENGTH)), true);
  assert.equal(renderer.isSupported(FLOW.padEnd(MAX_SOURCE_LENGTH + 1)), false);
  assert.deepEqual(renderer.detectDiagramType(SEQUENCE), { type: 'sequence', label: '时序图' });
  assert.deepEqual(renderer.render(FLOW.padEnd(MAX_SOURCE_LENGTH + 1)), { ok: false, reason: 'unsupported' });
  assert.deepEqual(renderer.render('plain text'), { ok: false, reason: 'unsupported' });
  assert.equal(renderer.getCached(FLOW), null);
  const first = renderer.render(FLOW, { theme: 'light' });
  assert.deepEqual(first, { ...image, diagramType: 'flowchart', diagramLabel: '流程图', dataUrl });
  renderer.render(SEQUENCE);
  assert.equal(renderer.getCached(FLOW), first, 'reads update LRU priority');
  renderer.render('pie\n"A": 1');
  assert.equal(renderer.getCached(SEQUENCE), null);
  assert.equal(renderer.render(FLOW), first);
  assert.equal(renders, 3);
  renderer.clearCache();
  assert.equal(renderer.getCached(FLOW), null);
  assert.notEqual(renderer.render(FLOW), first);
  assert.equal(renders, 4);
  renderer.dispose();
  assert.equal(renderer.getCached(FLOW), null);
});

test('shares one in-flight Promise and retries after failures or rejections', async () => {
  const pending = [];
  const renderer = createMermaidRenderer({ renderSvg: () => new Promise((resolve, reject) => pending.push({ resolve, reject })) });
  const first = renderer.render(SEQUENCE);
  assert.equal(renderer.render(SEQUENCE), first);
  assert.equal(pending.length, 1);
  pending[0].resolve({ ok: false, reason: 'syntax' });
  assert.deepEqual(await first, { ok: false, reason: 'syntax' });
  assert.equal(renderer.getCached(SEQUENCE), null);
  const second = renderer.render(SEQUENCE);
  pending[1].reject(new Error('failed'));
  assert.deepEqual(await second, { ok: false, reason: 'render' });
  const third = renderer.render(SEQUENCE);
  pending[2].resolve(image);
  const output = await third;
  assert.deepEqual(output, { ...image, diagramType: 'sequence', diagramLabel: '时序图', dataUrl });
  assert.equal(renderer.render(SEQUENCE), output, 'cache hit is synchronous');
});

function fakeBrowser({ base = '' } = {}) {
  const frames = [];
  const mounted = new Set();
  const messages = [];
  const timers = new Map();
  const listeners = new Set();
  let timerId = 0;
  const window = {
    location: { origin: 'https://example.test', pathname: '/tasks/id' },
    fetch: () => assert.fail('Mermaid assets should load directly in the iframe'),
    URL: { createObjectURL: () => assert.fail('Mermaid should never mount a blob iframe') },
    addEventListener: (type, fn) => { assert.equal(type, 'message'); listeners.add(fn); },
    removeEventListener: (type, fn) => { assert.equal(type, 'message'); listeners.delete(fn); },
    setTimeout(fn, ms) { timers.set(++timerId, { fn, ms }); return timerId; },
    clearTimeout: id => timers.delete(id),
  };
  const document = {
    querySelector(selector) {
      assert.equal(selector, 'meta[name="board-base-path"]');
      return base ? { content: base } : null;
    },
    createElement(tag) {
      assert.equal(tag, 'iframe');
      const attrs = {};
      const frame = {
        attrs,
        setAttribute: (key, value) => { attrs[key] = value; },
        addEventListener: (type, fn) => { assert.equal(type, 'error'); frame.emitError = fn; },
        contentWindow: { postMessage(data, origin) { messages.push({ frame, data, origin }); } },
        remove: () => mounted.delete(frame),
      };
      frames.push(frame);
      return frame;
    },
    body: { append(frame) { mounted.add(frame); } },
  };
  function emit(source, data) {
    for (const listener of [...listeners]) listener({ source, data });
  }
  function ready(frame) { emit(frame.contentWindow, { type: 'tower-mermaid-ready' }); }
  function result(frame, request, value = image) {
    emit(frame.contentWindow, { type: 'tower-mermaid-result', reqId: request.reqId, ...value });
  }
  function expire() {
    const [id, timer] = [...timers].at(0);
    timers.delete(id);
    timer.fn();
  }
  return { window, document, frames, mounted, messages, emit, ready, result, expire, timers, listeners };
}

test('mounts a single /tower iframe lazily and serializes requests after verified frame readiness', async () => {
  const env = fakeBrowser({ base: '/tower/' });
  const client = createMermaidSandboxClient(env);
  assert.equal(env.frames.length, 0);
  assert.equal(env.listeners.size, 0);
  assert.equal(env.timers.size, 0);
  const first = client.render(FLOW);
  const second = client.render(SEQUENCE);
  const [frame] = env.frames;
  assert.equal(frame.src, '/tower/mermaid-frame.html');
  assert.equal(frame.className, 'mermaid-sandbox-frame');
  assert.equal(frame.tabIndex, -1);
  assert.deepEqual(frame.attrs, { sandbox: 'allow-scripts', 'aria-hidden': 'true' });
  assert.equal(env.frames.length, 1);
  const [initTimer] = env.timers.keys();
  assert.equal(env.timers.get(initTimer).ms, 45000);
  env.ready({ contentWindow: {} });
  assert.ok(env.timers.has(initTimer));
  assert.equal(env.messages.length, 0);
  env.ready(frame);
  assert.equal(env.timers.has(initTimer), false);
  const [renderTimer] = env.timers.keys();
  assert.equal(env.timers.get(renderTimer).ms, 12000);
  env.ready(frame);
  assert.deepEqual([...env.timers.keys()], [renderTimer], 'duplicate readiness leaves the render deadline intact');
  const [{ data: firstReq, origin }] = env.messages;
  assert.deepEqual(firstReq, { type: 'tower-mermaid-render', reqId: firstReq.reqId, source: FLOW, theme: 'light' });
  assert.equal(origin, '*');
  env.result({ contentWindow: {} }, firstReq);
  env.result(frame, { reqId: 'wrong' });
  assert.equal(env.messages.length, 1, 'wrong source and request ID do not release the queue');
  env.result(frame, firstReq, { ...image, diagramType: 'flowchart-v2' });
  assert.deepEqual(await first, { ...image, diagramType: 'flowchart-v2', diagramLabel: '流程图', dataUrl });
  assert.equal(env.messages.length, 2);
  const secondReq = env.messages[1].data;
  assert.notEqual(secondReq.reqId, firstReq.reqId);
  assert.equal(secondReq.source, SEQUENCE);
  env.result(frame, secondReq);
  assert.equal((await second).diagramLabel, '时序图');
  assert.equal(env.mounted.size, 1);
  assert.equal(env.timers.size, 0);
  client.dispose();
  assert.equal(env.mounted.size, 0);
  assert.equal(env.listeners.size, 0);
});

test('renderer warmup is explicit, idempotent and recovers from an idle initialization timeout', async () => {
  const env = fakeBrowser();
  const renderer = createMermaidRenderer({ ...env, initTimeoutMs: 40, timeoutMs: 20 });
  assert.deepEqual(renderer.render('plain text'), { ok: false, reason: 'unsupported' });
  assert.equal(env.frames.length, 0);
  renderer.warmup();
  renderer.warmup();
  assert.equal(env.frames.length, 1);
  assert.deepEqual([...env.timers.values()].map(timer => timer.ms), [40]);
  assert.equal(env.messages.length, 0);
  env.expire();
  assert.equal(env.mounted.size, 0);
  assert.equal(env.listeners.size, 0);

  renderer.warmup();
  const warmed = env.frames[1];
  const [initTimer] = env.timers.keys();
  const rendering = renderer.render(FLOW);
  assert.deepEqual([...env.timers.keys()], [initTimer], 'rendering joins an in-progress warmup');
  assert.equal(env.messages.length, 0);
  env.ready(warmed);
  renderer.warmup();
  assert.equal(env.frames.length, 2);
  assert.deepEqual([...env.timers.values()].map(timer => timer.ms), [20]);
  env.result(warmed, env.messages[0].data);
  assert.equal((await rendering).ok, true);
  assert.equal(env.timers.size, 0);
  renderer.dispose();
  renderer.warmup();
  assert.equal(env.frames.length, 2);
  assert.equal(env.timers.size, 0);
});

test('rejects unsafe or invalid SVG, resets the iframe and leaves the result uncached', async () => {
  const env = fakeBrowser();
  const renderer = createMermaidRenderer(env);
  for (const rejected of [
    { ...image, svg: '<svg><script></script></svg>' },
    { ...image, svg: '<svg><script/></svg>' },
    { ...image, svg: '<svg><svg:script/></svg>' },
    { ...image, svg: '<svgish/>' },
    { ...image, width: 0 },
    { ...image, height: 1.5 },
  ]) {
    const promise = renderer.render(FLOW);
    const frame = env.frames.at(-1);
    env.ready(frame);
    env.result(frame, env.messages.at(-1).data, rejected);
    assert.deepEqual(await promise, { ok: false, reason: 'invalid-svg' });
    assert.equal(env.mounted.size, 0);
    assert.equal(renderer.getCached(FLOW), null);
  }
  assert.equal(env.frames.length, 6);
  const promise = renderer.render(FLOW);
  const frame = env.frames.at(-1);
  assert.equal(frame.src, '/mermaid-frame.html', 'nested location does not affect local URL');
  env.ready(frame);
  env.result(frame, env.messages.at(-1).data);
  const accepted = await promise;
  assert.equal(accepted.dataUrl, dataUrl);
  assert.equal(renderer.render(FLOW), accepted);
  renderer.dispose();
});

test('timeout recovers with a fresh frame and a subsequent frame error or dispose settles pending work', async () => {
  const env = fakeBrowser({ base: '/tower' });
  const renderer = createMermaidRenderer({ ...env, initTimeoutMs: 40, timeoutMs: 20 });
  const first = renderer.render(FLOW);
  const second = renderer.render(SEQUENCE);
  const [frame] = env.frames;
  assert.equal([...env.timers.values()][0].ms, 40);
  env.expire();
  assert.deepEqual(await first, { ok: false, reason: 'timeout' });
  assert.equal(renderer.getCached(FLOW), null);
  assert.equal(env.frames.length, 2);
  const recovered = env.frames[1];
  assert.equal(recovered.src, '/tower/mermaid-frame.html');
  assert.equal(env.mounted.size, 1);
  env.ready(frame);
  assert.equal(env.messages.length, 0);
  env.ready(recovered);
  env.result(recovered, env.messages[0].data);
  assert.equal((await second).ok, true);
  const timedOut = renderer.render(FLOW);
  assert.deepEqual([...env.timers.values()].map(timer => timer.ms), [20]);
  env.expire();
  assert.deepEqual(await timedOut, { ok: false, reason: 'timeout' });
  assert.equal(env.mounted.size, 0);
  const errored = renderer.render(FLOW);
  env.frames.at(-1).emitError();
  assert.deepEqual(await errored, { ok: false, reason: 'timeout' });
  const rendering = renderer.render(FLOW);
  const queued = renderer.render('gantt');
  renderer.dispose();
  assert.deepEqual(await rendering, { ok: false, reason: 'disposed' });
  assert.deepEqual(await queued, { ok: false, reason: 'disposed' });
  assert.equal(env.mounted.size, 0);
  assert.equal(env.timers.size, 0);
});
