import { nodePolygon } from './layout.js';

const FONT = '-apple-system, BlinkMacSystemFont, Segoe UI, PingFang SC, Hiragino Sans GB, Microsoft YaHei, sans-serif';
const EDGE = '#64748B';

function xml(value) {
  const entities = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&apos;', '=': '&#61;' };
  return String(value)
    .replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\ud800-\udfff\ufffe\uffff]/gu, '\ufffd')
    .replace(/[&<>"'=]/g, character => entities[character]);
}

function number(value) {
  return Math.round(value * 100) / 100;
}

function point({ x, y }) {
  return `${number(x)} ${number(y)}`;
}

function rect({ x, y, width, height }, radius, attributes) {
  return `<rect x="${number(x)}" y="${number(y)}" width="${number(width)}" height="${number(height)}" rx="${radius}" ${attributes}/>`;
}

function textLines(text, x, y, { fill, weight, align = 'middle' }) {
  const attributes = `fill="${xml(fill)}" font-family="${FONT}" font-size="${text.fontSize}" font-weight="${weight}" text-anchor="${align}" dominant-baseline="alphabetic" xml:space="preserve"`;
  return text.lines.map((line, index) => {
    const baseline = y + (index + 0.5) * text.lineHeight + text.fontSize * 0.34;
    return `<text x="${number(x)}" y="${number(baseline)}" ${attributes}>${xml(line)}</text>`;
  }).join('');
}

function nodeOutline(node, attributes) {
  const { width, height, shape } = node;
  const polygon = nodePolygon(node);
  if (polygon) return `<polygon points="${polygon.map(([x, y]) => `${number(x)},${number(y)}`).join(' ')}" stroke-linejoin="round" ${attributes}/>`;
  if (shape === 'circle' || shape === 'double-circle') {
    return `<circle cx="${width / 2}" cy="${height / 2}" r="${width / 2}" ${attributes}/>`;
  }
  if (shape === 'cylinder') {
    return `<path d="M 0 8 A ${width / 2} 8 0 0 1 ${width} 8 V ${height - 8} A ${width / 2} 8 0 0 1 0 ${height - 8} Z" ${attributes}/>`;
  }
  const radius = shape === 'stadium' ? number(Math.min(width, height) / 2) : shape === 'rounded' ? 12 : 7;
  return rect({ x: 0, y: 0, width, height }, radius, attributes);
}

function drawNode(node) {
  const { width, height, shape, text, style } = node;
  const decision = shape === 'diamond';
  const fill = style.fill ?? (decision ? '#EFF6FF' : '#FFFFFF');
  const stroke = style.stroke ?? (decision ? '#3B82F6' : '#A9B9CE');
  const strokeWidth = style.strokeWidth ?? 1.4;
  const dash = style.strokeDasharray ? ` stroke-dasharray="${xml(style.strokeDasharray)}"` : '';
  const detail = `fill="none" stroke="${xml(stroke)}" stroke-width="${strokeWidth}"${dash}`;
  const body = nodeOutline(node, `fill="${xml(fill)}" stroke="${xml(stroke)}" stroke-width="${strokeWidth}"${dash}`);
  const shadow = `<g transform="translate(0 3)">${nodeOutline(node, 'fill="#DCE5F1" fill-opacity="0.62"')}</g>`;
  let decoration = '';
  if (shape === 'double-circle') {
    decoration = `<circle cx="${width / 2}" cy="${height / 2}" r="${width / 2 - 5}" ${detail}/>`;
  } else if (shape === 'cylinder') {
    decoration = `<path d="M 0 8 A ${width / 2} 8 0 0 0 ${width} 8" ${detail}/>`;
  } else if (shape === 'subroutine') {
    decoration = `<path d="M 9 0 V ${height} M ${width - 9} 0 V ${height}" ${detail}/>`;
  }
  const inset = shape === 'cylinder' ? 3 : 0;
  const caption = textLines(text, width / 2, (height - text.height) / 2 + inset, { fill: style.color ?? '#25354A', weight: 550 });
  return `<g data-node="${xml(node.id)}" transform="translate(${number(node.x)} ${number(node.y)})">${shadow}${body}${decoration}${caption}</g>`;
}

function edgeEndpoint(segment, pathSegment, position, kind, order) {
  const tip = segment[position];
  const [near, far, opposite] = position === 'start' ? ['c1', 'c2', 'end'] : ['c2', 'c1', 'start'];
  let tangent;
  let tangentFrom;
  for (const key of [near, far, opposite]) {
    const dx = tip.x - segment[key].x;
    const dy = tip.y - segment[key].y;
    const length = Math.hypot(dx, dy);
    if (length > 1e-6) {
      tangent = { x: dx / length, y: dy / length };
      tangentFrom = key;
      break;
    }
  }
  if (!tangent) return '';

  const at = (back, across = 0) => ({
    x: tip.x - back * tangent.x - across * tangent.y,
    y: tip.y - back * tangent.y + across * tangent.x,
  });
  const attribute = `data-edge-${position}="${order}"`;
  const inset = { arrow: 4, circle: 8.1, cross: 4 }[kind];
  const span = Math.hypot(tip.x - segment[opposite].x, tip.y - segment[opposite].y);
  const trim = Math.min(inset, span * 0.8);
  pathSegment[position] = at(trim);
  // Shift the adjacent control point too, so trimming preserves the endpoint tangent.
  pathSegment[near] = { x: segment[near].x - trim * tangent.x, y: segment[near].y - trim * tangent.y };
  if (tangentFrom === opposite) pathSegment[far] = pathSegment[position];

  if (kind === 'arrow') {
    const points = [tip, at(10, 4.5), at(8), at(10, -4.5)].map(point).join(' ');
    return `<polygon ${attribute} points="${points}" fill="${EDGE}"/>`;
  }
  if (kind === 'circle') {
    const center = at(4.4);
    return `<circle ${attribute} cx="${number(center.x)}" cy="${number(center.y)}" r="3.6" fill="#FFFFFF" stroke="${EDGE}" stroke-width="1.6"/>`;
  }
  const cross = `M ${point(at(7.5, -3.35))} L ${point(at(0.8, 3.35))} M ${point(at(7.5, 3.35))} L ${point(at(0.8, -3.35))}`;
  return `<path ${attribute} d="${cross}" fill="none" stroke="${EDGE}" stroke-width="1.6" stroke-linecap="round"/>`;
}

function drawEdge(edge) {
  const segments = edge.segments.map(segment => ({ ...segment }));
  const start = edge.startMarker ? edgeEndpoint(edge.segments[0], segments[0], 'start', edge.startMarker, edge.order) : '';
  const end = edge.endMarker ? edgeEndpoint(edge.segments.at(-1), segments.at(-1), 'end', edge.endMarker, edge.order) : '';
  const path = `M ${point(segments[0].start)}${segments.map(({ c1, c2, end }) =>
    ` C ${point(c1)} ${point(c2)} ${point(end)}`).join('')}`;
  const dash = edge.stroke === 'dotted' ? ' stroke-dasharray="4 5"' : '';
  return `<path data-edge="${edge.order}" d="${path}" fill="none" stroke="${EDGE}" stroke-width="${edge.stroke === 'thick' ? 3 : 1.65}" stroke-linecap="round" stroke-linejoin="round"${dash}/>${start}${end}`;
}

function drawLabel({ labelBox: box, order }) {
  if (!box) return '';
  return `<g data-label="${order}">${rect(box, 6, 'fill="#FFFFFF" stroke="#D7E0EC" stroke-width="1"')}${textLines(box.text, box.x + box.width / 2, box.y + 4, { fill: '#475569', weight: 500 })}</g>`;
}

function drawFrame(group) {
  return `<g data-subgraph="${group.key}">${rect(group, 13, 'fill="#F3F6FA" fill-opacity="0.72" stroke="#B8C6D7" stroke-width="1.2" stroke-dasharray="5 4"')}</g>`;
}

function drawGroupTitle({ titleBox: box }) {
  return textLines(box.text, box.x, box.y, { fill: '#475569', weight: 650, align: 'start' });
}

export function renderFlowchartSvg(layout) {
  const { width, height, nodes, edges, subgraphs } = layout;
  const background = rect({ x: 0.5, y: 0.5, width: width - 1, height: height - 1 }, 12,
    'fill="#FAFBFD" stroke="#E2E8F0" stroke-width="1"');
  return [
    `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" role="img">`,
    background, ...subgraphs.map(drawFrame), ...nodes.map(drawNode), ...edges.map(drawEdge),
    ...subgraphs.map(drawGroupTitle), ...edges.map(drawLabel), '</svg>',
  ].join('\n');
}
