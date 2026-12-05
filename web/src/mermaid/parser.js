export const MAX_SOURCE_LENGTH = 65536;
const MAX_NODES = 250;
const MAX_EDGES = 500;
const MAX_NESTING = 64;
const directions = new Set(['TD', 'TB', 'BT', 'LR', 'RL']);
const ignoredCommands = new Set(['click', 'linkStyle', 'accTitle', 'accDescr', 'accTitle:', 'accDescr:']);
const identifierPattern = /[\p{L}\p{N}\p{M}_]+(?:[-.][\p{L}\p{N}\p{M}_]+)*/uy;
const headerPattern = /^(?:flowchart|graph)(?=\s|;|$)/i;
const delimiters = new Map([['(', ')'], ['[', ']'], ['{', '}']]);
const shapes = [
  ['(((', ')))', 'double-circle'], ['([', '])', 'stadium'],
  ['[[', ']]', 'subroutine'], ['[(', ')]', 'cylinder'],
  ['((', '))', 'circle'], ['{{', '}}', 'hexagon'],
  ['[/', ['/]', '\\]'], ['parallelogram', 'trapezoid']],
  ['[\\', ['\\]', '/]'], ['reverse-parallelogram', 'inverted-trapezoid']],
  ['[', ']', 'rectangle'], ['(', ')', 'rounded'], ['{', '}', 'diamond'],
  ['>', ']', 'flag'],
];
const colors = new Set([
  'none', 'transparent', 'black', 'white', 'gray', 'grey', 'silver', 'red', 'maroon',
  'orangered', 'orange', 'gold', 'yellow', 'olive', 'lime', 'green', 'seagreen',
  'teal', 'cyan', 'aqua', 'blue', 'navy', 'royalblue', 'skyblue', 'purple', 'indigo',
  'violet', 'magenta', 'fuchsia', 'pink', 'coral', 'tomato', 'brown', 'beige',
  'ivory', 'aliceblue', 'whitesmoke', 'lightgray', 'lightgrey', 'darkgray', 'darkgrey',
  'lightblue', 'darkblue', 'lightgreen', 'darkgreen', 'lightyellow', 'lavender',
  'slategray', 'slategrey', 'steelblue', 'rebeccapurple', 'darkred', 'darkorange',
]);

class ParseError extends Error {
  constructor(reason = 'syntax') {
    super(reason);
    this.reason = reason;
  }
}

function readQuoted(source, start) {
  const quote = source[start];
  let value = '';
  for (let i = start + 1; i < source.length; i++) {
    const char = source[i];
    if (char === quote) return { value, end: i + 1 };
    if (char === '\\' && [quote, '\\', 'n'].includes(source[i + 1])) {
      const escaped = source[++i];
      value += escaped === 'n' ? '\n' : escaped;
    } else {
      value += char;
    }
  }
  throw new ParseError();
}

function skipDirective(source, start) {
  for (let i = start + 3; i < source.length; i++) {
    if (source.startsWith('}%%', i)) return i + 3;
    if (source[i] === '"' || source[i] === "'") i = readQuoted(source, i).end - 1;
  }
  throw new ParseError();
}

function skipMetadata(source) {
  let index = 0;
  let frontmatter = false;
  while (index < source.length) {
    if (/\s/.test(source[index])) {
      index++;
    } else if (!frontmatter && /^---[^\S\r\n]*\r?\n/.test(source.slice(index))) {
      const closing = /^[\t ]*---[\t ]*\r?$/gm;
      closing.lastIndex = source.indexOf('\n', index) + 1;
      const match = closing.exec(source);
      if (!match) throw new ParseError();
      index = closing.lastIndex;
      frontmatter = true;
    } else if (source.startsWith('%%{', index)) {
      index = skipDirective(source, index);
    } else if (source.startsWith('%%', index)) {
      const newline = source.indexOf('\n', index);
      index = newline === -1 ? source.length : newline + 1;
    } else {
      break;
    }
  }
  return index;
}

export function isMermaidFlowchart(source) {
  if (typeof source !== 'string' || source.length > MAX_SOURCE_LENGTH) return false;
  try {
    return headerPattern.test(source.slice(skipMetadata(source)));
  } catch {
    return false;
  }
}

function* statements(source, offset) {
  let start = offset;
  let content = '';
  let first = true;
  const closes = [];
  for (let i = offset; i < source.length; i++) {
    const char = source[i];
    if (char === '"') {
      i = readQuoted(source, i).end - 1;
    } else if (!closes.length && source.startsWith('%%', i)) {
      content += source.slice(start, i);
      if (!source.startsWith('%%{', i)) {
        const newline = source.indexOf('\n', i);
        i = (newline === -1 ? source.length : newline) - 1;
      } else {
        i = skipDirective(source, i) - 1;
      }
      start = i + 1;
    } else if (char === closes.at(-1)) {
      closes.pop();
    } else if (closes.at(-1) !== '|' && delimiters.has(char)) {
      closes.push(delimiters.get(char));
    } else if (!closes.length && char === '|') {
      closes.push('|');
    } else if (!closes.length && char === '>' && source[i - 1] !== '-' &&
               source[i - 1] !== '=' && source[i - 1] !== '.') {
      closes.push(']');
    } else if (!closes.length && (char === ';' || char === '\n' || char === '\r')) {
      const statement = (content + source.slice(start, i)).trim();
      if (first || statement) yield statement;
      first = false;
      start = i + 1;
      content = '';
    }
  }
  if (closes.length) throw new ParseError();
  const statement = (content + source.slice(start)).trim();
  if (first || statement) yield statement;
}

function labelText(value) {
  return value.replace(/<br\s*\/?>/gi, '\n');
}

function plainLabel(value) {
  return labelText(value.trim().replace(/\\n/g, '\n'));
}

class Scanner {
  constructor(source) {
    this.source = source;
    this.index = 0;
  }

  space() {
    while (/\s/.test(this.source[this.index] ?? '')) this.index++;
  }

  get done() {
    this.space();
    return this.index === this.source.length;
  }

  starts(token) {
    return this.source.startsWith(token, this.index);
  }

  take(token) {
    if (!this.starts(token)) return false;
    this.index += token.length;
    return true;
  }

  identifier() {
    identifierPattern.lastIndex = this.index;
    const match = identifierPattern.exec(this.source);
    if (!match) throw new ParseError();
    this.index = identifierPattern.lastIndex;
    return match[0];
  }

  delimited(closes) {
    this.space();
    if (this.starts('"')) {
      const { value, end } = readQuoted(this.source, this.index);
      this.index = end;
      this.space();
      const closeIndex = closes.findIndex(token => this.take(token));
      if (closeIndex === -1) throw new ParseError();
      return { label: labelText(value), closeIndex };
    }
    const start = this.index;
    const nested = [];
    for (; this.index < this.source.length; this.index++) {
      if (!nested.length) {
        const closeIndex = closes.findIndex(token => this.starts(token));
        if (closeIndex !== -1) {
          const label = plainLabel(this.source.slice(start, this.index));
          this.index += closes[closeIndex].length;
          return { label, closeIndex };
        }
      }
      const char = this.source[this.index];
      if (char === nested.at(-1)) nested.pop();
      else if (closes[0] !== '|' && delimiters.has(char)) nested.push(delimiters.get(char));
    }
    throw new ParseError();
  }

  node() {
    this.space();
    const id = this.identifier();
    this.space();
    let shape;
    let label;
    for (const [open, close, kind] of shapes) {
      if (!this.take(open)) continue;
      const { label: text, closeIndex } = this.delimited(Array.isArray(close) ? close : [close]);
      shape = Array.isArray(kind) ? kind[closeIndex] : kind;
      label = text;
      break;
    }
    this.space();
    const classes = [];
    while (this.take(':::')) {
      classes.push(this.identifier());
      this.space();
    }
    return { id, shape, label, classes };
  }

  group() {
    const refs = [this.node()];
    while (this.take('&')) refs.push(this.node());
    return refs;
  }

  edge() {
    this.space();
    const start = this.index;
    const startMarker = this.take('<') ? 'arrow' : null;
    const stroke = this.starts('=') ? 'thick' : this.starts('-.') ? 'dotted' : 'solid';
    const symbol = stroke === 'thick' ? '=' : stroke === 'dotted' ? '.' : '-';
    if (stroke === 'dotted') this.take('-');
    while (this.take(symbol)) { /* Read the link length. */ }
    const count = this.index - start - Number(Boolean(startMarker)) - Number(stroke === 'dotted');
    const dottedTail = stroke === 'dotted' && this.take('-');
    let endMarker = null;
    if (stroke !== 'dotted' || dottedTail) {
      if (this.take('>')) endMarker = 'arrow';
      else if (stroke === 'solid' && this.take('o')) endMarker = 'circle';
      else if (stroke === 'solid' && this.take('x')) endMarker = 'cross';
    }
    const valid = stroke === 'dotted' ? count >= 1 && dottedTail : count >= (endMarker ? 2 : 3);
    let label = '';
    if (!valid) {
      const inlineStart = stroke === 'dotted' ? '-.' : symbol.repeat(2);
      this.index = start + Number(Boolean(startMarker));
      if (!this.take(inlineStart) || !/\s/.test(this.source[this.index] ?? '')) throw new ParseError();
      this.space();
      if (this.starts('"')) {
        const { value, end } = readQuoted(this.source, this.index);
        this.index = end;
        this.space();
        label = labelText(value);
        const tail = inlineTail(this.source.slice(this.index), stroke);
        if (!tail) throw new ParseError();
        this.index += tail[0].length;
        endMarker = tail[0].endsWith('>') ? 'arrow' : null;
      } else {
        const remaining = this.source.slice(this.index);
        const tail = (stroke === 'dotted' ? /\s(\.+->?)/ : stroke === 'thick' ? /\s(={2,}>|={3,})/ : /\s(-{2,}>|-{3,})/).exec(remaining);
        if (!tail || tail.index === 0) throw new ParseError();
        label = plainLabel(remaining.slice(0, tail.index));
        this.index += tail.index + tail[0].length;
        endMarker = tail[1].endsWith('>') ? 'arrow' : null;
      }
    } else {
      this.space();
      if (this.take('|')) label = this.delimited(['|']).label;
    }
    return { stroke, startMarker, endMarker, label };
  }
}

function inlineTail(source, stroke) {
  if (stroke === 'dotted') return /^\.+->?/.exec(source);
  if (stroke === 'thick') return /^(?:={2,}>|={3,})/.exec(source);
  return /^(?:-{2,}>|-{3,})/.exec(source);
}

function safeColor(value) {
  const normalized = value.toLowerCase();
  if (colors.has(normalized) || /^#(?:[\da-f]{3}|[\da-f]{4}|[\da-f]{6}|[\da-f]{8})$/.test(normalized)) {
    return normalized;
  }
  const rgb = /^rgb\(\s*(\d{1,3}%?)\s*,\s*(\d{1,3}%?)\s*,\s*(\d{1,3}%?)\s*\)$/.exec(normalized);
  if (rgb && rgb.slice(1).every(channel => parseInt(channel, 10) <= (channel.endsWith('%') ? 100 : 255))) {
    return `rgb(${rgb.slice(1).join(', ')})`;
  }
  return undefined;
}

function parseStyle(source) {
  const style = {};
  const properties = source.match(/(?:\\,|\([^()]*\)|[^(),])+|[^,]/g) ?? [];
  for (const property of properties) {
    const separator = property.indexOf(':');
    if (separator === -1) continue;
    const name = property.slice(0, separator).trim().toLowerCase();
    const value = property.slice(separator + 1).trim();
    if (name === 'fill' || name === 'stroke' || name === 'color') {
      const color = safeColor(value);
      if (color) style[name] = color;
    } else if (name === 'stroke-width' && /^\d+(?:\.\d+)?(?:px)?$/.test(value)) {
      const width = parseFloat(value);
      if (width <= 8) style.strokeWidth = width;
    } else if (name === 'stroke-dasharray' && /^\d+(?:\.\d+)?(?:(?:\s+|\\,)\d+(?:\.\d+)?){0,7}$/.test(value)) {
      style.strokeDasharray = value.replace(/\\,/g, ' ');
    }
  }
  return style;
}

function parseSubgraph(source) {
  const scanner = new Scanner(source);
  if (scanner.starts('"')) {
    const { value, end } = readQuoted(source, 0);
    scanner.index = end;
    if (!scanner.done) throw new ParseError();
    return { id: null, title: labelText(value) };
  }
  if (!source) throw new ParseError();
  if (/^[\p{L}\p{N}\p{M}_]/u.test(source)) {
    const id = scanner.identifier();
    if (scanner.done) return { id, title: id };
    if (scanner.take('[')) {
      const { label } = scanner.delimited([']']);
      if (!scanner.done) throw new ParseError();
      return { id, title: label };
    }
  }
  return { id: null, title: plainLabel(source) };
}

function safeNames(source) {
  return source.split(',').map(value => value.trim()).filter(value => /^[\p{L}\p{N}\p{M}_][\p{L}\p{N}\p{M}_.-]*$/u.test(value));
}

function readNamesAndRest(source) {
  const match = /^([^\s,]+(?:\s*,\s*[^\s,]+)*)\s+([\s\S]+)$/.exec(source);
  return match ? [safeNames(match[1]), match[2]] : [[], ''];
}

export function parseMermaidFlowchart(source) {
  if (source == null || source === '') return { ok: false, reason: 'empty' };
  if (typeof source !== 'string') return { ok: false, reason: 'unsupported' };
  if (source.length > MAX_SOURCE_LENGTH) return { ok: false, reason: 'limit' };
  try {
    return parse(source);
  } catch (error) {
    return { ok: false, reason: error instanceof ParseError ? error.reason : 'syntax' };
  }
}

function parse(source) {
  const offset = skipMetadata(source);
  if (offset === source.length) return { ok: false, reason: 'empty' };
  const header = headerPattern.exec(source.slice(offset));
  if (!header) return { ok: false, reason: 'unsupported' };
  const program = statements(source, offset + header[0].length);
  const headerRest = program.next().value;
  let direction = 'TD';
  let firstStatement;
  if (headerRest) {
    const headerScanner = new Scanner(headerRest);
    direction = headerScanner.identifier().toUpperCase();
    if (!directions.has(direction)) throw new ParseError();
    if (!headerScanner.done) firstStatement = headerScanner.source.slice(headerScanner.index);
  }

  const nodes = new Map();
  const edges = [];
  const subgraphs = [];
  const stack = [];
  const classDefs = new Map();
  const nodeClasses = new Map();
  const nodeStyles = new Map();
  let order = 0;

  function addClasses(id, classes) {
    if (!classes.length) return;
    if (!nodeClasses.has(id)) nodeClasses.set(id, new Set());
    const names = nodeClasses.get(id);
    for (const name of classes) names.add(name);
  }

  function remember(ref, group) {
    let node = nodes.get(ref.id);
    if (!node) {
      // A forward reference can resolve to a subgraph instead of a node.
      if (nodes.size >= 2 * MAX_NODES) throw new ParseError('limit');
      node = { id: ref.id, label: ref.id, shape: 'rectangle', group, order: order++, defined: false };
      nodes.set(ref.id, node);
    }
    if (ref.shape) {
      if (!node.defined && group !== null) node.group = group;
      node.label = ref.label;
      node.shape = ref.shape;
      node.defined = true;
    }
    addClasses(ref.id, ref.classes);
  }

  function readStatement(statement) {
    const current = stack.at(-1);
    const command = /^(\S+)\s+([\s\S]*)$/.exec(statement);
    if (statement === 'end') {
      if (!stack.length) throw new ParseError();
      stack.pop();
    } else if (statement === 'subgraph' || command?.[1] === 'subgraph') {
      if (stack.length >= MAX_NESTING || subgraphs.length >= MAX_NODES) throw new ParseError('limit');
      const group = parseSubgraph(command?.[2] ?? '');
      group.key = subgraphs.length;
      group.parent = current?.key ?? null;
      group.direction = null;
      group.order = order++;
      subgraphs.push(group);
      stack.push(group);
    } else if (current && command?.[1] === 'direction') {
      const localDirection = command[2].trim().toUpperCase();
      if (!directions.has(localDirection)) throw new ParseError();
      current.direction = localDirection;
    } else if (command?.[1] === 'classDef') {
      const [names, props] = readNamesAndRest(command[2]);
      const style = parseStyle(props);
      for (const name of names) classDefs.set(name, { ...classDefs.get(name), ...style });
    } else if (command?.[1] === 'class') {
      const [ids, names] = readNamesAndRest(command[2]);
      for (const id of ids) addClasses(id, safeNames(names));
    } else if (command?.[1] === 'style') {
      const [ids, props] = readNamesAndRest(command[2]);
      const style = parseStyle(props);
      for (const id of ids) nodeStyles.set(id, { ...nodeStyles.get(id), ...style });
    } else if (!ignoredCommands.has(command?.[1] ?? statement)) {
      const scanner = new Scanner(statement);
      const parent = current?.key ?? null;
      let refs = scanner.group();
      for (const ref of refs) remember(ref, parent);
      while (!scanner.done) {
        const edge = scanner.edge();
        const next = scanner.group();
        if (edges.length + refs.length * next.length > MAX_EDGES) throw new ParseError('limit');
        for (const ref of next) remember(ref, parent);
        for (const { id: from } of refs) {
          for (const { id: to } of next) edges.push({ from, to, ...edge, order: edges.length });
        }
        refs = next;
      }
    }
  }

  if (firstStatement) readStatement(firstStatement);
  for (const statement of program) readStatement(statement);
  if (stack.length) throw new ParseError();
  if (!nodes.size) return { ok: false, reason: 'empty' };

  const groupIds = new Set(subgraphs.map(group => group.id).filter(Boolean));
  const linkedIds = new Set(edges.flatMap(edge => [edge.from, edge.to]));
  const visibleNodes = [];
  for (const { defined, ...node } of nodes.values()) {
    if (!defined && groupIds.has(node.id) && linkedIds.has(node.id)) continue;
    node.classes = [...(nodeClasses.get(node.id) ?? [])];
    node.style = Object.assign({}, classDefs.get('default'), ...node.classes.map(name => classDefs.get(name)), nodeStyles.get(node.id));
    visibleNodes.push(node);
    if (visibleNodes.length > MAX_NODES) throw new ParseError('limit');
  }
  if (!visibleNodes.length) return { ok: false, reason: 'empty' };
  return { ok: true, diagramType: 'flowchart', direction, nodes: visibleNodes, edges, subgraphs };
}
