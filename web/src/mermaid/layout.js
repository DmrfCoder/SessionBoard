const NODE_FONT = 14;
const EDGE_FONT = 12;
const TITLE_FONT = 13;
const MARGIN = 28;
const COMPONENT_GAP = 56;
const COMPONENT_ROW_WIDTH = 1320;
const NODE_GAP = 38;
const LABEL_PADDING = 6;
const ROUTE_PADDING = 10;
const LOOP_REACH = 50;
const LOOP_SPACING = 18;
const LOOP_LABEL_GAP = 12;
const closingPunctuation = /[，。、；：！？）》」』】〕〉）,!?:;.)\]}]/u;
const openingPunctuation = /[（《「『【〔〈(\[{]/u;
const wideCharacter = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}\p{Extended_Pictographic}\u3000-\u303f\uff01-\uff60\uffe0-\uffe6]/u;
const chineseWords = typeof Intl.Segmenter === 'function' ? new Intl.Segmenter('zh', { granularity: 'word' }) : null;

function glyphWidth(character, fontSize) {
  if (/[\p{Mark}\u200d]/u.test(character)) return 0;
  if (wideCharacter.test(character)) return fontSize;
  if (/[\t ]/.test(character)) return fontSize * 0.34;
  if (/[ilI1.,'`:;!|]/.test(character)) return fontSize * 0.3;
  if (/[MW@%&#]/.test(character)) return fontSize * 0.9;
  if (/[A-Z0-9]/.test(character)) return fontSize * 0.67;
  return fontSize * 0.58;
}

function lineBreak(left, right) {
  if (!right) return true;
  if (openingPunctuation.test(left) || closingPunctuation.test(right)) return false;
  return /\s/.test(left) || /[-/，、；：。]/u.test(left) || wideCharacter.test(left) || wideCharacter.test(right);
}

function measureText(text, fontSize, limit, balance = false) {
  const lines = [];
  let width = 0;
  for (const paragraph of text.split(/\r\n?|\n/)) {
    const characters = Array.from(paragraph);
    const sizes = characters.map(character => glyphWidth(character, fontSize));
    const balanceParagraph = balance && /\p{Script=Han}/u.test(paragraph);
    let remainingWidth = balanceParagraph ? sizes.reduce((sum, size) => sum + size, 0) : 0;
    const wordBreaks = new Set();
    if (chineseWords && remainingWidth > limit) {
      let index = 0;
      for (const { segment } of chineseWords.segment(paragraph)) {
        index += Array.from(segment).length;
        wordBreaks.add(index);
      }
    }
    if (!characters.length) lines.push('');
    for (let start = 0; start < characters.length;) {
      let end = start;
      let usedWidth = 0;
      let breakAt = start;
      let preferredAt = start;
      let balancedAt = start;
      let bestCost = Infinity;
      const lineCount = Math.ceil(remainingWidth / limit);
      while (end < characters.length && usedWidth + sizes[end] <= limit) {
        usedWidth += sizes[end++];
        const left = characters[end - 1];
        const right = characters[end];
        if (lineBreak(left, right)) {
          breakAt = end;
          const natural = /[，、；：。\s]/u.test(left) || openingPunctuation.test(right);
          if (natural && usedWidth >= limit / 2) preferredAt = end;
          if (lineCount > 1 && remainingWidth - usedWidth <= (lineCount - 1) * limit) {
            const preference = natural ? 1.5 : wordBreaks.has(end) ? 1 : 0;
            const cost = Math.abs(usedWidth - remainingWidth / lineCount) - preference * fontSize;
            if (cost < bestCost) {
              bestCost = cost;
              balancedAt = end;
            }
          }
        }
      }
      if (end < characters.length && breakAt > start) {
        end = balancedAt > start ? balancedAt : preferredAt > start ? preferredAt : breakAt;
      }
      if (end < characters.length && closingPunctuation.test(characters[end]) && end - start > 1) end--;
      if (end === start) end++;
      const line = characters.slice(start, end).join('');
      lines.push(line);
      const lineWidth = sizes.slice(start, end).reduce((sum, size) => sum + size, 0);
      width = Math.max(width, lineWidth);
      if (balanceParagraph) remainingWidth -= lineWidth;
      start = end;
    }
  }
  const lineHeight = Math.ceil(fontSize * 1.34);
  return { lines, width: Math.ceil(width), height: lines.length * lineHeight, fontSize, lineHeight };
}

function nodeDimensions(node) {
  const text = measureText(node.label, NODE_FONT, 220);
  let width = Math.max(62, text.width + 32);
  let height = Math.max(42, text.height + 20);
  if (node.shape === 'diamond') {
    width = Math.max(84, text.width * 1.66 + 28);
    height = Math.max(60, text.height * 2.1 + 18);
  } else if (node.shape === 'circle' || node.shape === 'double-circle') {
    const inset = node.shape === 'double-circle' ? 28 : 18;
    width = height = Math.max(50, Math.ceil(Math.hypot(text.width, text.height) + inset));
  } else if (node.shape === 'cylinder') {
    height += 16;
  } else if (node.shape === 'stadium') {
    width = Math.max(width, text.width + height);
  } else if (node.shape === 'hexagon' || node.shape === 'flag' || node.shape.includes('trapezoid') || node.shape.includes('parallelogram')) {
    width += 16;
  } else if (node.shape === 'subroutine') {
    width += 12;
  }
  return { ...node, text, width: Math.ceil(width), height: Math.ceil(height) };
}

export function nodePolygon(node) {
  const { shape, width: w, height: h } = node;
  const inset = Math.min(17, w / 5);
  switch (shape) {
    case 'diamond': return [[w / 2, 0], [w, h / 2], [w / 2, h], [0, h / 2]];
    case 'hexagon': return [[inset, 0], [w - inset, 0], [w, h / 2], [w - inset, h], [inset, h], [0, h / 2]];
    case 'flag': return [[0, 0], [w - inset, 0], [w, h / 2], [w - inset, h], [0, h]];
    case 'parallelogram': return [[inset, 0], [w, 0], [w - inset, h], [0, h]];
    case 'reverse-parallelogram': return [[0, 0], [w - inset, 0], [w, h], [inset, h]];
    case 'trapezoid': return [[inset, 0], [w - inset, 0], [w, h], [0, h]];
    case 'inverted-trapezoid': return [[0, 0], [w, 0], [w - inset, h], [inset, h]];
    default: return null;
  }
}

function edgeDimensions(edge) {
  const text = edge.label ? measureText(edge.label, EDGE_FONT, 184, true) : null;
  return {
    ...edge,
    text,
    labelWidth: text ? text.width + 18 : 0,
    labelHeight: text ? text.height + 8 : 0,
  };
}

function isVertical(direction) {
  return direction === 'TD' || direction === 'TB' || direction === 'BT';
}

function isReverse(direction) {
  return direction === 'BT' || direction === 'RL';
}

function makeHierarchy(ast) {
  const root = { key: null, direction: ast.direction, children: [], edges: [], parent: null };
  const groups = new Map([[null, root]]);
  const endpoints = new Map();
  for (const group of ast.subgraphs) {
    const parent = groups.get(group.parent);
    const entry = { ...group, parent, direction: group.direction || parent.direction, children: [], edges: [] };
    if (group.id !== null) endpoints.set(group.id, entry);
    groups.set(group.key, entry);
    parent.children.push(entry);
  }
  for (const node of ast.nodes) {
    const parent = groups.get(node.group);
    const entry = { ...nodeDimensions(node), parent };
    parent.children.push(entry);
    endpoints.set(node.id, entry);
  }
  for (const edge of ast.edges) {
    const from = endpoints.get(edge.from);
    const to = endpoints.get(edge.to);
    const lineage = new Map();
    for (let child = from; child.parent; child = child.parent) lineage.set(child.parent, child);
    let targetUnit = to;
    while (!lineage.has(targetUnit.parent)) targetUnit = targetUnit.parent;
    const common = targetUnit.parent;
    common.edges.push({ ...edgeDimensions(edge), fromEntry: from, toEntry: to, fromUnit: lineage.get(common), toUnit: targetUnit });
  }
  return root;
}

function weakComponents(children, edges) {
  const neighbors = new Map(children.map(unit => [unit, []]));
  for (const { fromUnit, toUnit } of edges) {
    neighbors.get(fromUnit).push(toUnit);
    neighbors.get(toUnit).push(fromUnit);
  }
  const seen = new Set();
  const components = [];
  const componentByUnit = new Map();
  for (const child of children) {
    if (seen.has(child)) continue;
    const units = [child];
    const component = { units, edges: [] };
    seen.add(child);
    for (const unit of units) {
      componentByUnit.set(unit, component);
      for (const neighbor of neighbors.get(unit)) {
        if (seen.has(neighbor)) continue;
        seen.add(neighbor);
        units.push(neighbor);
      }
    }
    units.sort((a, b) => a.order - b.order);
    components.push(component);
  }
  for (const edge of edges) componentByUnit.get(edge.fromUnit).edges.push(edge);
  return components;
}

function layerUnits({ units, edges }) {
  const out = new Map(units.map(unit => [unit, new Set()]));
  const incoming = new Map(units.map(unit => [unit, new Set()]));
  for (const { fromUnit, toUnit } of edges) {
    if (fromUnit === toUnit) continue;
    out.get(fromUnit).add(toUnit);
    incoming.get(toUnit).add(fromUnit);
  }
  const finished = [];
  const state = new Map();
  const back = new Map(units.map(unit => [unit, new Set()]));
  function visit(unit) {
    state.set(unit, 'active');
    const targets = [...out.get(unit)].sort((a, b) => a.order - b.order);
    for (const target of targets) {
      if (state.get(target) === 'active') back.get(unit).add(target);
      else if (!state.has(target)) visit(target);
    }
    state.set(unit, 'done');
    finished.push(unit);
  }
  for (const unit of units) {
    if (!state.has(unit) && !incoming.get(unit).size) visit(unit);
  }
  for (const unit of units) if (!state.has(unit)) visit(unit);

  const ranks = new Map(units.map(unit => [unit, 0]));
  for (const unit of finished.reverse()) {
    for (const target of out.get(unit)) {
      if (back.get(unit).has(target)) continue;
      ranks.set(target, Math.max(ranks.get(target), ranks.get(unit) + 1));
    }
  }
  const layers = Array.from({ length: 1 + Math.max(...ranks.values()) }, () => []);
  for (const unit of units) layers[ranks.get(unit)].push(unit);
  const positions = new Map();
  function update(index) {
    layers[index].forEach((unit, slot) => positions.set(unit, (slot + 0.5) / layers[index].length));
  }
  layers.forEach((_, index) => update(index));
  function reorder(index, neighborLayers, forward) {
    const scores = new Map();
    for (const unit of layers[index]) {
      let points = 0;
      let weight = 0;
      for (const neighbor of neighborLayers.get(unit)) {
        const distance = forward ? index - ranks.get(neighbor) : ranks.get(neighbor) - index;
        if (distance <= 0) continue;
        points += positions.get(neighbor) / distance;
        weight += 1 / distance;
      }
      scores.set(unit, weight ? points / weight : positions.get(unit));
    }
    layers[index].sort((a, b) => scores.get(a) - scores.get(b));
    update(index);
  }
  for (let sweep = 0; sweep < 4; sweep++) {
    for (let i = 1; i < layers.length; i++) reorder(i, incoming, true);
    for (let i = layers.length - 2; i >= 0; i--) reorder(i, out, false);
  }
  return { ranks, layers };
}

function pairEdges(edges) {
  const pairs = new Map();
  for (const edge of edges) {
    const a = Math.min(edge.fromEntry.order, edge.toEntry.order);
    const b = Math.max(edge.fromEntry.order, edge.toEntry.order);
    const key = `${a}/${b}`;
    if (!pairs.has(key)) pairs.set(key, []);
    pairs.get(key).push(edge);
  }
  return pairs.values();
}

function unitDimensions(component, layers, vertical) {
  const dimensions = new Map();
  for (const row of layers) {
    row.forEach((unit, index) => {
      dimensions.set(unit, {
        cross: vertical ? unit.width : unit.height,
        depth: vertical ? unit.height : unit.width,
        labelSpan: 0,
        loopSpan: 0,
        loopSide: index < (row.length - 1) / 2 ? -1 : 1,
      });
    });
  }
  for (const pair of pairEdges(component.edges)) {
    const first = pair[0];
    const maxCross = Math.max(...pair.map(edge => vertical ? edge.labelWidth : edge.labelHeight));
    if (first.fromUnit === first.toUnit && first.fromEntry === first.toEntry) {
      // Both control points contribute a combined 3/4 at the midpoint.
      const outerReach = (LOOP_REACH + LOOP_SPACING * (pair.length - 1)) * 0.75;
      dimensions.get(first.fromUnit).loopSpan = Math.ceil(outerReach + LOOP_LABEL_GAP + LABEL_PADDING + 2 + maxCross);
    } else {
      const maxSpan = maxCross + Math.min(55, 14 * (pair.length - 1));
      for (const unit of [first.fromUnit, first.toUnit]) {
        const item = dimensions.get(unit);
        item.labelSpan = Math.max(item.labelSpan, maxSpan);
      }
    }
  }
  return dimensions;
}

function layerGaps(component, ranks, layerCount, vertical) {
  const gaps = Array(Math.max(0, layerCount - 1)).fill(78);
  const labeled = gaps.map(() => 0);
  for (const pair of pairEdges(component.edges)) {
    const { fromUnit, toUnit } = pair[0];
    const from = ranks.get(fromUnit);
    const to = ranks.get(toUnit);
    if (from === to) continue;
    const maxDepth = Math.max(...pair.map(edge => vertical ? edge.labelHeight : edge.labelWidth));
    const gap = maxDepth + 48 + Math.min(48, 12 * (pair.length - 1));
    for (let rank = Math.min(from, to); rank < Math.max(from, to); rank++) {
      gaps[rank] = Math.max(gaps[rank], gap);
      if (maxDepth) labeled[rank]++;
    }
  }
  return gaps.map((gap, rank) => gap + Math.min(42, Math.max(0, labeled[rank] - 1) * 21));
}

function emptyDiagram() {
  return { nodes: [], edges: [], subgraphs: [] };
}

function merge(target, diagram) {
  target.nodes.push(...diagram.nodes);
  target.edges.push(...diagram.edges);
  target.subgraphs.push(...diagram.subgraphs);
}

function placeUnits(component, direction) {
  const vertical = isVertical(direction);
  const reverse = isReverse(direction);
  const { ranks, layers } = layerUnits(component);
  const dimensions = unitDimensions(component, layers, vertical);
  const gaps = layerGaps(component, ranks, layers.length, vertical);
  const diagram = emptyDiagram();
  let depth = 0;
  for (let rank = 0; rank < layers.length; rank++) {
    const row = layers[rank];
    const depthSize = Math.max(...row.map(unit => dimensions.get(unit).depth));
    const spans = row.map(unit => {
      const item = dimensions.get(unit);
      return Math.max(item.cross, item.labelSpan) + item.loopSpan;
    });
    let cross = -(spans.reduce((sum, span) => sum + span, 0) + NODE_GAP * (row.length - 1)) / 2;
    for (let index = 0; index < row.length; index++) {
      const unit = row[index];
      const item = dimensions.get(unit);
      const unitCross = cross + (spans[index] - item.cross - item.loopSide * item.loopSpan) / 2;
      const unitDepth = reverse ? -depth - (depthSize + item.depth) / 2 : depth + (depthSize - item.depth) / 2;
      const x = vertical ? unitCross : unitDepth;
      const y = vertical ? unitDepth : unitCross;
      if (unit.children) {
        translateDiagram(unit.diagram, x, y);
        merge(diagram, unit.diagram);
        unit.frame.rank = rank;
        unit.frame.loopSide = item.loopSide;
      } else {
        diagram.nodes.push({
          id: unit.id, label: unit.label, text: unit.text, style: unit.style, shape: unit.shape,
          order: unit.order, rank, loopSide: item.loopSide, x, y, width: unit.width, height: unit.height,
        });
      }
      cross += spans[index] + NODE_GAP;
    }
    depth += depthSize + (gaps[rank] ?? 0);
  }
  return diagram;
}

function center(rect, axis) {
  return axis === 'x' ? rect.x + rect.width / 2 : rect.y + rect.height / 2;
}

function crossAxis(axis) {
  return axis === 'x' ? 'y' : 'x';
}

function extent(rect, axis) {
  return axis === 'x' ? rect.width : rect.height;
}

function at(axis, depth, cross) {
  return axis === 'x' ? { x: depth, y: cross } : { x: cross, y: depth };
}

function port(node, axis, side, offset) {
  const cross = crossAxis(axis);
  const crossRadius = extent(node, cross) / 2;
  const depthRadius = extent(node, axis) / 2;
  const displacement = Math.max(-crossRadius * 0.71, Math.min(crossRadius * 0.71, offset));
  let boundary = side * depthRadius;
  const polygon = nodePolygon(node);
  if (polygon) {
    const depthIndex = axis === 'x' ? 0 : 1;
    const crossIndex = 1 - depthIndex;
    const crossPosition = displacement + crossRadius;
    const hits = [];
    for (let i = 0; i < polygon.length; i++) {
      const a = polygon[i];
      const b = polygon[(i + 1) % polygon.length];
      if (crossPosition < Math.min(a[crossIndex], b[crossIndex]) || crossPosition > Math.max(a[crossIndex], b[crossIndex])) continue;
      const span = b[crossIndex] - a[crossIndex];
      if (!span) hits.push(a[depthIndex] - depthRadius, b[depthIndex] - depthRadius);
      else hits.push(a[depthIndex] - depthRadius + (b[depthIndex] - a[depthIndex]) * (crossPosition - a[crossIndex]) / span);
    }
    if (hits.length) boundary = side > 0 ? Math.max(...hits) : Math.min(...hits);
  } else if (node.shape === 'circle' || node.shape === 'double-circle') {
    boundary *= Math.sqrt(1 - (displacement / crossRadius) ** 2);
  } else if (node.shape === 'cylinder' && axis === 'y') {
    boundary -= side * 8 * (1 - Math.sqrt(1 - (displacement / crossRadius) ** 2));
  } else if (node.shape === 'rounded' || node.shape === 'stadium') {
    const radius = node.shape === 'stadium' ? Math.min(crossRadius, depthRadius) : Math.min(12, crossRadius, depthRadius);
    const corner = Math.max(0, Math.abs(displacement) - (crossRadius - radius));
    boundary -= side * (radius - Math.sqrt(radius ** 2 - corner ** 2));
  }
  return at(axis, center(node, axis) + boundary + side * 2, center(node, cross) + displacement);
}

function curve(start, c1, c2, end) {
  return { start, c1, c2, end };
}

function cubicPoint({ start, c1, c2, end }, t) {
  const u = 1 - t;
  return {
    x: u ** 3 * start.x + 3 * u ** 2 * t * c1.x + 3 * u * t ** 2 * c2.x + t ** 3 * end.x,
    y: u ** 3 * start.y + 3 * u ** 2 * t * c1.y + 3 * u * t ** 2 * c2.y + t ** 3 * end.y,
  };
}

function straight(start, end) {
  const between = t => ({ x: start.x + (end.x - start.x) * t, y: start.y + (end.y - start.y) * t });
  return curve(start, between(1 / 3), between(2 / 3), end);
}

function roundedWaypoints(points) {
  const result = [];
  let start = points[0];
  for (let i = 1; i < points.length - 1; i++) {
    const prev = points[i - 1];
    const corner = points[i];
    const next = points[i + 1];
    const inLength = Math.hypot(prev.x - corner.x, prev.y - corner.y);
    const outLength = Math.hypot(next.x - corner.x, next.y - corner.y);
    if (!inLength || !outLength) continue;
    const radius = Math.min(14, inLength / 2, outLength / 2);
    const before = { x: corner.x + (prev.x - corner.x) * radius / inLength, y: corner.y + (prev.y - corner.y) * radius / inLength };
    const after = { x: corner.x + (next.x - corner.x) * radius / outLength, y: corner.y + (next.y - corner.y) * radius / outLength };
    result.push(straight(start, before), curve(before, corner, corner, after));
    start = after;
  }
  result.push(straight(start, points.at(-1)));
  return result;
}

function overlap(a, b, gap = 0) {
  return a.x < b.x + b.width + gap && a.x + a.width + gap > b.x &&
    a.y < b.y + b.height + gap && a.y + a.height + gap > b.y;
}

function padded(rect, padding) {
  return { x: rect.x - padding, y: rect.y - padding, width: rect.width + 2 * padding, height: rect.height + 2 * padding };
}

function limits(points) {
  let x = Infinity;
  let y = Infinity;
  let right = -Infinity;
  let bottom = -Infinity;
  for (const point of points) {
    x = Math.min(x, point.x);
    y = Math.min(y, point.y);
    right = Math.max(right, point.x);
    bottom = Math.max(bottom, point.y);
  }
  return Number.isFinite(x) ? { x, y, width: right - x, height: bottom - y } : { x: 0, y: 0, width: 0, height: 0 };
}

function curveBox(segment) {
  return limits([segment.start, segment.c1, segment.c2, segment.end]);
}

function lineHitsBox(start, end, rect) {
  let lower = 0;
  let upper = 1;
  for (const axis of ['x', 'y']) {
    const min = rect[axis];
    const max = min + extent(rect, axis);
    const delta = end[axis] - start[axis];
    if (delta === 0) {
      if (start[axis] < min || start[axis] > max) return false;
      continue;
    }
    const a = (min - start[axis]) / delta;
    const b = (max - start[axis]) / delta;
    lower = Math.max(lower, Math.min(a, b));
    upper = Math.min(upper, Math.max(a, b));
    if (lower > upper) return false;
  }
  return true;
}

function samplePath(segments) {
  const samples = [];
  for (const segment of segments) {
    for (let step = 0; step < 12; step++) samples.push(cubicPoint(segment, step / 12));
  }
  samples.push(segments.at(-1).end);
  const distances = [0];
  for (let i = 1; i < samples.length; i++) {
    distances.push(distances[i - 1] + Math.hypot(samples[i].x - samples[i - 1].x, samples[i].y - samples[i - 1].y));
  }
  return { samples, distances, box: limits(samples) };
}

function routeHitsBox(route, rect) {
  if (!overlap(route.box, rect)) return false;
  return route.samples.some((point, index) => index > 0 && lineHitsBox(route.samples[index - 1], point, rect));
}

function detour(start, end, axis, side, obstacles) {
  const cross = crossAxis(axis);
  const depthSpan = (end[axis] - start[axis]) * side;
  if (depthSpan < 28) return null;
  const midpoint = (start[cross] + end[cross]) / 2;
  const near = Math.min(26, depthSpan / 4);
  const channels = new Set([midpoint]);
  for (const box of obstacles) {
    channels.add(box[cross] - 14);
    channels.add(box[cross] + extent(box, cross) + 14);
  }
  const candidates = [...channels].sort((a, b) => Math.abs(a - midpoint) - Math.abs(b - midpoint));
  for (const channel of candidates.slice(0, 36)) {
    const path = roundedWaypoints([
      start, at(axis, start[axis] + side * near, start[cross]),
      at(axis, start[axis] + side * near, channel), at(axis, end[axis] - side * near, channel),
      at(axis, end[axis] - side * near, end[cross]), end,
    ]);
    const sampled = samplePath(path);
    if (obstacles.every(box => !routeHitsBox(sampled, box))) return path;
  }
  return null;
}

function routeLink({ start: from, end: to, axis, side, startOffset, endOffset, lane, startPeers, endPeers }, obstacles) {
  const cross = crossAxis(axis);
  const start = port(from, axis, side, startOffset);
  const end = port(to, axis, -side, endOffset);
  const depthSpan = Math.abs(end[axis] - start[axis]);
  const reach = Math.max(20, depthSpan * 0.46);
  const bulge = lane * 1.14;
  const crossSpan = end[cross] - start[cross];
  const fanOut = !lane && startPeers > endPeers ? crossSpan * 0.86 : 0;
  const fanIn = !lane && endPeers > startPeers ? crossSpan * 0.86 : 0;
  const path = [curve(start, at(axis, start[axis] + side * reach, start[cross] + bulge + fanOut),
    at(axis, end[axis] - side * reach, end[cross] + bulge - fanIn), end)];
  if (!obstacles.length) return path;
  const sampled = samplePath(path);
  if (obstacles.every(box => !routeHitsBox(sampled, box))) return path;
  return detour(start, end, axis, side, obstacles) ?? path;
}

function routeLoop(node, axis, side, index) {
  const cross = crossAxis(axis);
  const radius = extent(node, cross) / 2;
  const separation = Math.min(14, radius * 0.45) + Math.min(6, index * 2);
  const start = port(node, axis, side, -separation);
  const end = port(node, axis, side, separation);
  const reach = Math.max(start[axis] * side, end[axis] * side) + LOOP_REACH + LOOP_SPACING * index;
  const spread = separation + 16 + 3 * index;
  return [curve(start, at(axis, reach * side, center(node, cross) - spread), at(axis, reach * side, center(node, cross) + spread), end)];
}

function routeSpecs(edges, diagram, direction) {
  const nodes = new Map([...diagram.nodes, ...diagram.subgraphs].map(node => [node.order, node]));
  const ports = new Map();
  const forwardAxis = isVertical(direction) ? 'y' : 'x';
  const specs = [];
  for (const pair of pairEdges(edges)) {
    const from = nodes.get(pair[0].fromEntry.order);
    const to = nodes.get(pair[0].toEntry.order);
    const axis = Math.abs(center(from, forwardAxis) - center(to, forwardAxis)) > 2 ? forwardAxis : crossAxis(forwardAxis);
    const labelCross = Math.max(...pair.map(edge => axis === 'x' ? edge.labelHeight : edge.labelWidth));
    const spacing = Math.max(42, Math.min(114, labelCross * 0.53 + 17));
    let ordered = pair;
    if (from !== to && pair.some(edge => edge.fromEntry !== pair[0].fromEntry)) {
      ordered = [...pair].sort((a, b) => Number(a.fromEntry !== pair[0].fromEntry) - Number(b.fromEntry !== pair[0].fromEntry));
    }
    ordered.forEach((edge, index) => {
      const start = nodes.get(edge.fromEntry.order);
      const end = nodes.get(edge.toEntry.order);
      if (start === end) {
        const loopAxis = crossAxis(forwardAxis);
        specs.push({ edge, start, end, axis: loopAxis, side: start.loopSide || 1, loopIndex: index, lane: 0 });
        return;
      }
      const side = center(end, axis) >= center(start, axis) ? 1 : -1;
      const lane = (index - (pair.length - 1) / 2) * (pair.length > 4 ? Math.min(26, spacing) : spacing);
      const spec = { edge, start, end, axis, side, lane, startOffset: 0, endOffset: 0 };
      specs.push(spec);
      for (const [node, other, portSide, offset] of [[start, end, side, 'startOffset'], [end, start, -side, 'endOffset']]) {
        const key = `${node.order}/${axis}/${portSide}`;
        if (!ports.has(key)) ports.set(key, []);
        ports.get(key).push({ spec, offset, node, targetCross: center(other, crossAxis(axis)) + lane * 0.68 });
      }
    });
  }
  for (const entries of ports.values()) {
    entries.sort((a, b) => a.targetCross - b.targetCross || a.spec.edge.order - b.spec.edge.order);
    const span = Math.min(15, extent(entries[0].node, crossAxis(entries[0].spec.axis)) * 0.66 / Math.max(1, entries.length - 1));
    entries.forEach(({ spec, offset }, index) => {
      spec[offset] = (index - (entries.length - 1) / 2) * span;
      if (offset === 'startOffset') spec.startPeers = entries.length;
      else spec.endPeers = entries.length;
    });
  }
  return specs.sort((a, b) => a.edge.order - b.edge.order);
}

function pointOnPath(route, fraction) {
  const { samples, distances } = route;
  const distance = distances.at(-1) * fraction;
  const index = Math.max(1, distances.findIndex(value => value >= distance));
  const a = samples[index - 1];
  const b = samples[index];
  const t = (distance - distances[index - 1]) / (distances[index] - distances[index - 1] || 1);
  return { x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t };
}

function placeLabel(spec, occupied, routes) {
  const { edge, route, axis, side, lane, loopIndex } = spec;
  const loop = loopIndex !== undefined;
  const labelAxis = loop ? axis : crossAxis(axis);
  const labelSide = loop ? side : Math.sign(lane);
  const label = { width: edge.labelWidth, height: edge.labelHeight, text: edge.text };
  const ideal = pointOnPath(route, 0.5);
  const offset = loop ? extent(label, labelAxis) / 2 + LOOP_LABEL_GAP : labelSide ? 11 : 0;
  ideal[labelAxis] += labelSide * offset;
  let free;
  function tryPoint(x, y) {
    const candidate = { ...label, x: x - label.width / 2, y: y - label.height / 2 };
    if (occupied.some(box => overlap(candidate, box, LABEL_PADDING))) return null;
    const clearance = padded(candidate, 3);
    if (loop && routeHitsBox(route, clearance)) return null;
    free ??= candidate;
    if (routes.some(other => other !== route && routeHitsBox(other, clearance))) return null;
    return candidate;
  }
  const centered = tryPoint(ideal.x, ideal.y);
  if (centered) return centered;
  const nearby = [];
  for (const fraction of [0.42, 0.58, 0.34, 0.66, 0.25, 0.75, 0.5, 0.17, 0.83]) {
    const onPath = pointOnPath(route, fraction);
    for (const adjustment of [0, 12, -12, 24, -24, 40, -40]) {
      const point = { ...onPath };
      point[labelAxis] += labelSide * offset + adjustment;
      nearby.push({ ...point, cost: Math.hypot(point.x - ideal.x, point.y - ideal.y) + Math.abs(adjustment) * 0.4 });
    }
  }
  nearby.sort((a, b) => a.cost - b.cost);
  for (const point of nearby) {
    const candidate = tryPoint(point.x, point.y);
    if (candidate) return candidate;
  }
  if (free) return free;
  for (const distance of [58, 86, 120, 164]) {
    for (const [x, y] of [[0, -1], [0, 1], [1, 0], [-1, 0], [1, -1], [-1, -1], [1, 1], [-1, 1]]) {
      const candidate = tryPoint(ideal.x + x * distance, ideal.y + y * distance);
      if (candidate) return candidate;
    }
    if (free) return free;
  }
  // Dense charts still get a readable label if every nearby position is occupied.
  const right = Math.max(ideal.x, ...occupied.map(box => box.x + box.width));
  return { ...label, x: right + 2 * LABEL_PADDING, y: ideal.y - label.height / 2 };
}

function routeEdges(edges, diagram, direction) {
  const specs = routeSpecs(edges, diagram, direction);
  const titles = diagram.subgraphs.map(group => group.titleBox);
  const occupied = [...diagram.nodes, ...titles, ...diagram.edges.flatMap(edge => edge.labelBox ? [edge.labelBox] : [])];
  const routes = diagram.edges.map(edge => samplePath(edge.segments));
  for (const spec of specs) {
    const { start, end, axis, side, loopIndex } = spec;
    if (loopIndex !== undefined) {
      spec.segments = routeLoop(start, axis, side, loopIndex);
    } else {
      const obstacles = occupied.filter(box => box !== start && box !== end).map(box => padded(box, ROUTE_PADDING));
      spec.segments = routeLink(spec, obstacles);
    }
    spec.route = samplePath(spec.segments);
    routes.push(spec.route);
  }
  // Loops get the first placement choice so their labels stay beside the loop.
  const labeled = specs.filter(spec => spec.edge.text).sort((a, b) => Number(b.loopIndex !== undefined) - Number(a.loopIndex !== undefined));
  for (const spec of labeled) {
    spec.labelBox = placeLabel(spec, occupied, routes);
    occupied.push(spec.labelBox);
  }
  for (const { edge, segments, labelBox } of specs) {
    const { from, to, label, stroke, startMarker, endMarker, order } = edge;
    diagram.edges.push({ from, to, label, stroke, startMarker, endMarker, order, segments, labelBox });
  }
}

function translateDiagram(diagram, dx, dy) {
  function translate(rect) {
    rect.x += dx;
    rect.y += dy;
  }
  for (const node of diagram.nodes) translate(node);
  for (const group of diagram.subgraphs) {
    translate(group);
    translate(group.titleBox);
  }
  for (const edge of diagram.edges) {
    if (edge.labelBox) translate(edge.labelBox);
    edge.segments = edge.segments.map(segment => {
      const moved = point => ({ x: point.x + dx, y: point.y + dy });
      return curve(moved(segment.start), moved(segment.c1), moved(segment.c2), moved(segment.end));
    });
  }
}

function diagramBounds(diagram) {
  const boxes = [...diagram.nodes, ...diagram.subgraphs];
  for (const edge of diagram.edges) {
    if (edge.labelBox) boxes.push(edge.labelBox);
    for (const segment of edge.segments) boxes.push(curveBox(segment));
  }
  return limits(boxes.flatMap(box => [box, { x: box.x + box.width, y: box.y + box.height }]));
}

function arrangeContainer(container) {
  const children = container.children.sort((a, b) => a.order - b.order);
  for (const unit of children) {
    if (!unit.children) continue;
    unit.diagram = arrangeContainer(unit);
    const bounds = diagramBounds(unit.diagram);
    const text = measureText(unit.title, TITLE_FONT, 230);
    const titleBox = { x: 18, y: 12, width: text.width, height: text.height, text };
    const top = 24 + text.height;
    translateDiagram(unit.diagram, 22 - bounds.x, top - bounds.y);
    unit.width = Math.max(96, text.width + 36, bounds.width + 44);
    unit.height = Math.max(66, bounds.height + top + 21);
    unit.frame = { id: unit.id, key: unit.key, parent: unit.parent.key, title: unit.title, order: unit.order,
      direction: unit.direction, titleBox, x: 0, y: 0, width: unit.width, height: unit.height };
    unit.diagram.subgraphs.unshift(unit.frame);
  }
  const result = emptyDiagram();
  const vertical = isVertical(container.direction);
  let x = 0;
  let y = 0;
  let rowHeight = 0;
  for (const component of weakComponents(children, container.edges)) {
    const diagram = placeUnits(component, container.direction);
    routeEdges(component.edges, diagram, container.direction);
    const bounds = diagramBounds(diagram);
    if (vertical && x && x + bounds.width > COMPONENT_ROW_WIDTH) {
      x = 0;
      y += rowHeight + COMPONENT_GAP;
      rowHeight = 0;
    }
    translateDiagram(diagram, x - bounds.x, y - bounds.y);
    merge(result, diagram);
    if (vertical) {
      x += bounds.width + COMPONENT_GAP;
      rowHeight = Math.max(rowHeight, bounds.height);
    } else {
      y += bounds.height + COMPONENT_GAP;
    }
  }
  return result;
}

export function layoutFlowchart(ast) {
  if (!ast?.ok) return ast;
  const root = makeHierarchy(ast);
  const diagram = arrangeContainer(root);
  const bounds = diagramBounds(diagram);
  translateDiagram(diagram, MARGIN - bounds.x, MARGIN - bounds.y);
  diagram.nodes.sort((a, b) => a.order - b.order);
  diagram.edges.sort((a, b) => a.order - b.order);
  diagram.subgraphs.sort((a, b) => a.order - b.order);
  return {
    ...diagram, ok: true, direction: ast.direction,
    width: Math.ceil(bounds.width + 2 * MARGIN), height: Math.ceil(bounds.height + 2 * MARGIN),
  };
}
