import assert from 'node:assert/strict';
import test from 'node:test';
import {
  createMermaidRenderer, isMermaidFlowchart, layoutFlowchart, parseMermaidFlowchart, renderMermaidToSvg,
} from '../web/src/mermaid/index.js';
import { renderFlowchartSvg } from '../web/src/mermaid/svg.js';

const screenshot = `flowchart TD
    U["你看到的会议室（根会话） "] --> M["总控经理（底层子会话） "]
    M -->|"派活"| W["干活的子角色"]
    W -->|"跑通真实测试命令（无权直接写档案） "| W
    W -->|"汇报结果"| M
    M -->|"给你清爽总结：已验证通过"| U

    M -.->|"坑1：归档器只听总控摘要，还把命令当噪声滤掉"| A["问题档案"]
    M -.->|"坑2：归档器顺手把进度记在底层子会话名下"| L["进度显旧：回根会话看还是昨天"]

    D["老会话写的飞书技术文档（含测试步骤） "] -.->|"坑3：只认本会话新建、不抽正文，彻底断链"| X["进不了档案"]`;

function parse(source) {
  const ast = parseMermaidFlowchart(source);
  assert.equal(ast.ok, true, `expected a flowchart, got ${ast.reason}`);
  return ast;
}

function render(source) {
  const result = renderMermaidToSvg(source);
  assert.equal(result.ok, true, `expected an SVG, got ${result.reason}`);
  return result;
}

function overlaps(a, b) {
  return a.x < b.x + b.width && b.x < a.x + a.width && a.y < b.y + b.height && b.y < a.y + a.height;
}

function within(outer, inner, margin = 0) {
  return inner.x >= outer.x + margin && inner.y >= outer.y + margin &&
    inner.x + inner.width <= outer.x + outer.width - margin &&
    inner.y + inner.height <= outer.y + outer.height - margin;
}

function cubicPoint({ start, c1, c2, end }, t) {
  const u = 1 - t;
  return {
    x: u ** 3 * start.x + 3 * u ** 2 * t * c1.x + 3 * u * t ** 2 * c2.x + t ** 3 * end.x,
    y: u ** 3 * start.y + 3 * u ** 2 * t * c1.y + 3 * u * t ** 2 * c2.y + t ** 3 * end.y,
  };
}

function pathHitsBox(edge, box) {
  for (const segment of edge.segments) {
    for (let i = 1; i < 100; i++) {
      const { x, y } = cubicPoint(segment, i / 100);
      if (x > box.x && y > box.y && x < box.x + box.width && y < box.y + box.height) return true;
    }
  }
  return false;
}

function verifyBoxes(layout) {
  const canvas = { x: 0, y: 0, width: layout.width, height: layout.height };
  const boxes = [...layout.nodes, ...layout.edges.flatMap(edge => edge.labelBox ? [edge.labelBox] : []),
    ...layout.subgraphs.map(group => group.titleBox)];
  boxes.forEach((box, index) => {
    assert.ok(within(canvas, box, 24), `box ${index} is clipped`);
    for (const other of boxes.slice(index + 1)) assert.equal(overlaps(box, other), false, `box ${index} overlaps another box`);
  });
  for (const group of layout.subgraphs) assert.ok(within(canvas, group, 24));
  for (const edge of layout.edges) {
    for (const segment of edge.segments) {
      for (const point of Object.values(segment)) {
        assert.ok(within(canvas, { ...point, width: 0, height: 0 }, 24), `${edge.from} -> ${edge.to} is clipped`);
      }
    }
  }
}

test('lays out the screenshot with 7 nodes, 8 edges, and collision-free labels', () => {
  const ast = parse(screenshot);
  const layout = layoutFlowchart(ast);
  const output = render(screenshot);
  const nodes = Object.fromEntries(layout.nodes.map(node => [node.id, node]));
  const [down, dispatch, loop, report, up, archive, stale, document] = layout.edges;
  assert.equal(output.diagramType, 'flowchart');
  assert.equal(output.nodeCount, 7);
  assert.equal(output.edgeCount, 8);
  assert.equal(output.direction, 'TD');
  assert.deepEqual(Object.keys(nodes), ['U', 'M', 'W', 'A', 'L', 'D', 'X']);
  assert.deepEqual([nodes.U.rank, nodes.M.rank, nodes.W.rank, nodes.A.rank, nodes.L.rank], [0, 1, 2, 2, 2]);
  assert.equal(nodes.U.label, '你看到的会议室（根会话） ');
  assert.equal(loop.label, '跑通真实测试命令（无权直接写档案） ');
  assert.deepEqual(loop.labelBox.text.lines, ['跑通真实测试命令', '（无权直接写档案） ']);
  assert.deepEqual(archive.labelBox.text.lines, ['坑1：归档器只听总控摘要，', '还把命令当噪声滤掉']);
  const [firstLine, secondLine] = stale.labelBox.text.lines;
  assert.equal(stale.labelBox.text.lines.length, 2);
  assert.equal(firstLine + secondLine, stale.label);
  assert.ok(Math.abs(firstLine.length - secondLine.length) <= 2);
  assert.deepEqual(document.labelBox.text.lines, ['坑3：只认本会话新建、', '不抽正文，彻底断链']);
  const loopMidpoint = cubicPoint(loop.segments[0], 0.5);
  assert.ok(nodes.W.x - loopMidpoint.x >= 34);
  assert.ok(loopMidpoint.x - (loop.labelBox.x + loop.labelBox.width) >= 9);
  assert.ok(layout.nodes.every(node => !pathHitsBox(loop, node)), 'the loop enters a node');
  assert.ok(nodes.D.x - Math.max(nodes.L.x + nodes.L.width, stale.labelBox.x + stale.labelBox.width) >= 52);
  assert.ok(down.segments[0].start.x < up.segments.at(-1).end.x);
  assert.ok(dispatch.segments.at(-1).end.x < report.segments[0].start.x);
  assert.ok(cubicPoint(down.segments[0], 0.5).x < cubicPoint(up.segments[0], 0.5).x);
  assert.ok(cubicPoint(dispatch.segments[0], 0.5).x < cubicPoint(report.segments[0], 0.5).x);
  verifyBoxes(layout);
  for (const edge of layout.edges) {
    for (const other of layout.edges) {
      if (edge !== other && other.labelBox) {
        assert.equal(pathHitsBox(edge, other.labelBox), false, `${edge.from} -> ${edge.to} crosses ${other.label}`);
      }
    }
  }
  assert.equal((output.svg.match(/data-node=/g) ?? []).length, 7);
  assert.equal((output.svg.match(/data-edge=/g) ?? []).length, 8);
  assert.equal((output.svg.match(/<polygon data-edge-end=/g) ?? []).length, 8);
  assert.ok(output.svg.lastIndexOf('data-node=') < output.svg.indexOf('data-edge='));
  assert.ok(output.svg.lastIndexOf('data-edge-end=') < output.svg.indexOf('data-label='));
  assert.equal((output.svg.match(/data-label=/g) ?? []).length, 7);
  assert.equal(output.dataUrl, 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(output.svg));
  assert.match(output.svg, new RegExp(`width="${output.width}" height="${output.height}" viewBox="0 0 ${output.width} ${output.height}"`));
  assert.match(output.svg, /<rect x="0\.5" y="0\.5"[^>]+rx="12" fill="#FAFBFD" stroke="#E2E8F0" stroke-width="1"\/>/);
});

test('honors all directions and packs disconnected components with a visible gap', () => {
  for (const direction of ['TD', 'TB', 'BT', 'LR', 'RL']) {
    const source = `graph ${direction}; A --> B --> C; D --> E`;
    const layout = layoutFlowchart(parse(source));
    const [a, b, c, d] = layout.nodes;
    assert.equal(render(source).direction, direction);
    const axis = direction.endsWith('R') || direction === 'RL' ? 'x' : 'y';
    const step = direction === 'BT' || direction === 'RL' ? -1 : 1;
    assert.ok(step * (b[axis] - a[axis]) > 0);
    assert.ok(step * (c[axis] - b[axis]) > 0);
    if (axis === 'y') assert.ok(d.x - (a.x + a.width) >= 52);
    else assert.ok(d.y - (a.y + a.height) >= 52);
    verifyBoxes(layout);
  }
  assert.equal(render('flowchart\nA').direction, 'TD');
  assert.equal(render('graph; A').direction, 'TD');
  assert.equal(render('flowchart LR A --> B').nodeCount, 2);
  assert.equal(render("graph %%{init: {'text': '}%%'}}%% LR; A").direction, 'LR');
  const source = `flowchart TD\n${Array.from({ length: 8 }, (_, i) => `N${i}[${'测'.repeat(14)}]`).join(';')}`;
  const layout = layoutFlowchart(parse(source));
  assert.ok(layout.nodes.at(-1).y - (layout.nodes[0].y + layout.nodes[0].height) >= 52);
  verifyBoxes(layout);
});

test('scans quoted labels, escaped quotes, intentional whitespace, and metadata', () => {
  const source = String.raw`﻿---
config:
  theme: neutral
---
%% comment before header
%%{init: {"theme": "base", "quoted": "}%%"}}%%
flowchart TD %% inline comment
  A["中文（全角） (ASCII) [x] | --> : \\"quoted\\" %% still text <br>第二行<br/>第三行\n第四行 "] -->|"条件 | [a] --> : \\"ok\\" "| B
  %%{init: {"theme": "base"}}%%
  B["defined later; comment stays %%"]`;
  // String.raw keeps the Mermaid escape sequences visible in the fixture.
  const input = source.replaceAll('\\\\"', '\\"');
  assert.equal(isMermaidFlowchart(input), true);
  const ast = parse(input);
  assert.deepEqual(ast.nodes.map(node => node.label), [
    '中文（全角） (ASCII) [x] | --> : "quoted" %% still text \n第二行\n第三行\n第四行 ',
    'defined later; comment stays %%',
  ]);
  assert.equal(ast.edges[0].label, '条件 | [a] --> : "ok" ');
  const layout = layoutFlowchart(ast);
  assert.equal(layout.nodes[0].text.lines.join('').replace(/第二行第三行第四行 /, ''), '中文（全角） (ASCII) [x] | --> : "quoted" %% still text ');
  assert.ok(layout.nodes[0].text.lines.includes('第二行'));
  assert.match(render(input).svg, /xml:space="preserve"/);
});

test('supports all node shapes and fills in definitions after bare references', () => {
  const source = String.raw`flowchart TD
A --> B; B --> C
A["rect"]; B(rounded); C([capsule]); D[[subroutine]]; E[(database)]
F((circle)); G(((double))); H{decision}; I{{hex}}; J>flag]
K[/skew/]; L[\reverse\]; M[/trap\]; N[\inverted/]`;
  const ast = parse(source);
  assert.deepEqual(ast.nodes.map(node => node.label), ['rect', 'rounded', 'capsule', 'subroutine', 'database', 'circle', 'double', 'decision', 'hex', 'flag', 'skew', 'reverse', 'trap', 'inverted']);
  assert.deepEqual(ast.nodes.map(node => node.shape), [
    'rectangle', 'rounded', 'stadium', 'subroutine', 'cylinder', 'circle', 'double-circle', 'diamond',
    'hexagon', 'flag', 'parallelogram', 'reverse-parallelogram', 'trapezoid', 'inverted-trapezoid',
  ]);
  const output = render(source);
  assert.equal(output.nodeCount, 14);
  assert.match(output.svg, /fill="#EFF6FF" stroke="#3B82F6"/);
  assert.match(output.svg, /<circle[^>]+ r="/);
  assert.match(output.svg, /<polygon[^>]+ points="|<polygon points="/);
});

test('recognizes edge styles, both label forms, and endpoint markers', () => {
  const source = `flowchart LR
A --> B; A ---> B; A -.-> B; A -..-> B; A ==> B; A ===> B
A --- B; A -.- B; A === B; A <--> B; A <-.-> B; A <==> B; A --o B; A --x B
A -->|"条件 | 确认"| B; A -->|文本| B
A -- 行内文本 --> B; A -. 点线文本 .-> B; A == 粗线文本 ==> B
A -- "ASCII --> [X] | 中文 " --> B`;
  const edges = parse(source).edges;
  assert.deepEqual(edges.slice(0, 14).map(({ stroke, startMarker, endMarker }) => [stroke, startMarker, endMarker]), [
    ['solid', null, 'arrow'], ['solid', null, 'arrow'], ['dotted', null, 'arrow'], ['dotted', null, 'arrow'],
    ['thick', null, 'arrow'], ['thick', null, 'arrow'], ['solid', null, null], ['dotted', null, null], ['thick', null, null],
    ['solid', 'arrow', 'arrow'], ['dotted', 'arrow', 'arrow'], ['thick', 'arrow', 'arrow'],
    ['solid', null, 'circle'], ['solid', null, 'cross'],
  ]);
  assert.deepEqual(edges.slice(14).map(edge => edge.label), ['条件 | 确认', '文本', '行内文本', '点线文本', '粗线文本', 'ASCII --> [X] | 中文 ']);
  const svg = render(source).svg;
  assert.match(svg, /stroke-dasharray="4 5"/);
  assert.match(svg, /stroke-width="3"/);
  assert.doesNotMatch(svg, /<marker\b|\bmarker-(?:start|end)=|url\(#/);
  assert.match(svg, /<polygon data-edge-start="9"[^>]*\/><polygon data-edge-end="9"[^>]*\/>/);
  assert.doesNotMatch(svg, /data-edge-end="[678]"/);
  assert.match(svg, /<circle data-edge-end="12"[^>]* r="3\.6" fill="#FFFFFF" stroke="#64748B" stroke-width="1\.6"\/>/);
  assert.match(svg, /<path data-edge-end="13" d="M [^"]+ L [^"]+ M [^"]+ L [^"]+" fill="none"/);
  verifyBoxes(layoutFlowchart(parse(source)));
});

test('anchors arrow tips to the original ports and trims their paths along fallback tangents', () => {
  const first = { x: 20, y: 30 };
  const middle = { x: 70, y: 30 };
  const last = { x: 70, y: 80 };
  const edge = {
    order: 0, startMarker: 'arrow', endMarker: 'arrow', segments: [
      { start: first, c1: first, c2: middle, end: middle },
      { start: middle, c1: last, c2: last, end: last },
    ],
  };
  const svg = renderFlowchartSvg({ width: 100, height: 100, nodes: [], edges: [edge], subgraphs: [] });
  assert.match(svg, /data-edge="0" d="M 24 30 C 24 30 70 30 70 30 C 70 76 70 76 70 76"/);
  assert.match(svg, /<polygon data-edge-start="0" points="20 30 30 25\.5 28 30 30 34\.5"/);
  assert.match(svg, /<polygon data-edge-end="0" points="70 80 65\.5 70 70 72 74\.5 70"/);
  assert.deepEqual(edge.segments.map(({ start, end }) => [start, end]), [[first, middle], [middle, last]]);
});

test('expands chain and ampersand groups, then separates parallel edges', () => {
  const ast = parse('flowchart TD; A & B -->|first| C & D --> E; A -->|parallel| C; C -->|back| A');
  assert.deepEqual(ast.edges.map(({ from, to }) => [from, to]), [
    ['A', 'C'], ['A', 'D'], ['B', 'C'], ['B', 'D'], ['C', 'E'], ['D', 'E'], ['A', 'C'], ['C', 'A'],
  ]);
  const layout = layoutFlowchart(ast);
  const [forward, parallel, back] = [layout.edges[0], layout.edges[6], layout.edges[7]];
  assert.notEqual(forward.segments[0].start.x, parallel.segments[0].start.x);
  assert.notDeepEqual(parallel.segments, back.segments);
  verifyBoxes(layout);
});

test('routes a long edge around the middle node in either orientation', () => {
  for (const direction of ['TD', 'LR']) {
    const layout = layoutFlowchart(parse(`flowchart ${direction}; A --> B --> C; A -->|绕过中间节点| C`));
    const skipped = layout.nodes[1];
    const longEdge = layout.edges[2];
    assert.ok(longEdge.segments.length > 1);
    assert.equal(pathHitsBox(longEdge, skipped), false);
    verifyBoxes(layout);
  }
});

test('fits nested subgraphs and their titles around direction-aware contents', () => {
  const source = `flowchart TD
subgraph outer ["外层 [标题]"]
  direction LR
  A[开始] --> B[中段]
  subgraph inner [内层]
    direction BT
    C -->|从下向上| D
  end
  B --> C
end
outer --> Finish
subgraph "带空格的标题"
  Q
end
subgraph 自然 标题
  R
end`;
  const ast = parse(source);
  assert.deepEqual(ast.subgraphs.map(({ id, title, parent, direction }) => [id, title, parent, direction]), [
    ['outer', '外层 [标题]', null, 'LR'], ['inner', '内层', 0, 'BT'],
    [null, '带空格的标题', null, null], [null, '自然 标题', null, null],
  ]);
  const layout = layoutFlowchart(ast);
  const [outer, inner] = layout.subgraphs;
  const [a, b, c, d] = layout.nodes;
  assert.ok(a.x < b.x);
  assert.ok(c.y > d.y);
  for (const box of [a, b, inner]) assert.ok(within(outer, box, 12));
  for (const box of [c, d]) assert.ok(within(inner, box, 12));
  assert.ok(outer.titleBox.y + outer.titleBox.height < a.y);
  assert.ok(inner.titleBox.y + inner.titleBox.height < d.y);
  assert.match(render(source).svg, /data-subgraph="0".*stroke-dasharray="5 4"/);
  assert.equal(render(source).nodeCount, 7);
  verifyBoxes(layout);
});

test('safely resolves class definitions, class directives, suffixes and node styles', () => {
  const source = String.raw`flowchart TD
A["<script onload=boom>& <foreignObject> <style>"]:::warm -->|"\" onload=alert(1) <image href='https://bad.example'>"| B
B --> C
classDef default fill:white,stroke:lightgray
classDef warm fill:#ABC,stroke:rgb(10, 20, 30),color:navy,stroke-width:2px,stroke-dasharray:4\,3
classDef hot,cold color:rgb(10%, 20%, 30%),extra:bad
class B, C hot
style A fill:#aabbccdd,stroke-width:3
style A fill:url(https://bad.example),color:rgb(999, 0, 0),stroke:var(--trick),onload:run
style B fill:expression(alert(1)),stroke:#abz,stroke-width:999
click A "javascript:alert(1)" "Ignored tooltip"
linkStyle 0 stroke:#fff,stroke-width:4px`;
  const ast = parse(source);
  assert.deepEqual(ast.nodes[0].style, {
    fill: '#aabbccdd', stroke: 'rgb(10, 20, 30)', color: 'navy', strokeWidth: 3, strokeDasharray: '4 3',
  });
  for (const node of ast.nodes.slice(1)) {
    assert.deepEqual(node.style, { fill: 'white', stroke: 'lightgray', color: 'rgb(10%, 20%, 30%)' });
  }
  const svg = render(source).svg;
  assert.doesNotMatch(svg, /<(?:style|script|foreignObject|image)\b|\sstyle\s*=|\son\w+\s*=|\shref\s*=|javascript:/i);
  assert.match(svg, /&lt;script onload&#61;boom&gt;&amp;/);
  assert.match(svg, /&quot; onload&#61;alert\(1\)/);
  assert.match(svg, /fill="#aabbccdd" stroke="rgb\(10, 20, 30\)" stroke-width="3"/);
  assert.doesNotMatch(svg, /url\(|Ignored tooltip|#abz/i);
});

test('rejects unsupported, empty and unfinished diagrams without throwing', () => {
  for (const type of ['sequenceDiagram', 'classDiagram', 'erDiagram', 'gantt', 'pie', 'stateDiagram-v2']) {
    assert.equal(isMermaidFlowchart(type), false);
    assert.deepEqual(renderMermaidToSvg(`${type}\nA --> B`), { ok: false, reason: 'unsupported' });
  }
  for (const source of ['', undefined, null, ' %% only a comment', 'flowchart TD\n%% no nodes',
    'graph LR; subgraph empty; end; empty --> empty']) {
    assert.deepEqual(renderMermaidToSvg(source), { ok: false, reason: 'empty' });
  }
  for (const source of ['flowchart XX', 'flowchart TD\nA -->', 'flowchart TD\nA &', 'flowchart TD\nA["未闭合',
    'flowchart TD\nA([shape]', 'flowchart TD\nA -->|未闭合', 'flowchart TD\nA -->|"label" x|B',
    'flowchart TD\nsubgraph pending\nA', 'flowchart TD\nA\nend', '---\nunfinished', '%%{unfinished']) {
    assert.deepEqual(renderMermaidToSvg(source), { ok: false, reason: 'syntax' }, source);
  }
  assert.equal(isMermaidFlowchart('flowchart TD\nA -->'), true);
  assert.deepEqual(renderMermaidToSvg({ toString() { throw Error('must not coerce'); } }), { ok: false, reason: 'unsupported' });
  const unicode = render('flowchart\nA["测试😀\ud800\u0000"]');
  assert.match(unicode.svg, /测试😀��/u);
});

test('enforces source, node, and expanded edge limits at their boundaries', () => {
  const nodeSource = count => `flowchart TD\n${Array.from({ length: count }, (_, index) => `N${index}`).join(';')}`;
  const edgeSource = count => `flowchart TD\n${'A --> B;'.repeat(count)}`;
  const prefix = 'flowchart TD\nA\n%%';
  const maxSource = prefix + 'X'.repeat(65536 - prefix.length);
  assert.equal(render(maxSource).nodeCount, 1);
  assert.equal(render(nodeSource(250)).nodeCount, 250);
  assert.equal(render(edgeSource(500)).edgeCount, 500);
  const group = prefix => Array.from({ length: 23 }, (_, index) => `${prefix}${index}`).join(' & ');
  for (const source of [`${maxSource}X`, nodeSource(251), edgeSource(501), `flowchart\n${group('A')} --> ${group('B')}`]) {
    assert.deepEqual(renderMermaidToSvg(source), { ok: false, reason: 'limit' });
  }
});

test('uses an LRU cache with a configurable capacity, a default of 64, and explicit clearing', () => {
  const renderer = createMermaidRenderer({ maxEntries: 2 });
  const one = 'flowchart; one';
  const two = 'flowchart; two';
  const three = 'flowchart; three';
  const first = renderer.render(one);
  const second = renderer.render(two);
  assert.equal(renderer.isSupported(one), true);
  assert.equal(renderer.isSupported('sequenceDiagram'), false);
  assert.equal(renderer.render(one), first);
  renderer.render(three);
  assert.equal(renderer.render(one), first);
  assert.notEqual(renderer.render(two), second);
  renderer.clearCache();
  assert.notEqual(renderer.render(one), first);
  const failed = renderer.render('flowchart\nA -->');
  assert.equal(renderer.render('flowchart\nA -->'), failed);
  assert.ok(Object.isFrozen(failed));
  const defaults = createMermaidRenderer();
  const oldest = defaults.render(one);
  for (let i = 0; i < 63; i++) defaults.render(`graph TD; x${i}`);
  assert.equal(defaults.render(one), oldest);
  for (let i = 0; i < 64; i++) defaults.render(`graph TD; y${i}`);
  assert.notEqual(defaults.render(one), oldest);
  const disabled = createMermaidRenderer({ maxEntries: 0 });
  assert.notEqual(disabled.render(one), disabled.render(one));
});
