#!/usr/bin/env node
// Check that a built board page is equivalent to the page it was split from.
//
//   node web/tools/verify-split.mjs [--before FILE | --before-ref REV] [--after FILE] [--src DIR] [--quiet]
//
//   --before FILE     the page before the split (default: `git show tatai-v1:assets/dashboard.html`)
//   --before-ref REV  take assets/dashboard.html from another git revision instead
//   --after FILE      the built page (default: assets/dashboard.html)
//   --src DIR         sources the built page was assembled from (default: web/src); only used to
//                     report differences as file:line as well as page line
//
// Exit status 0: equivalent; 1: not equivalent (every difference is listed with its location);
// 2: the check could not run (unreadable or unparsable input).
//
// What "equivalent" means (docs: web/README.md, "核对工具"):
//
// 1. Script. Both pages' legacy script (the only inline <script> of the old page; the last inline
//    <script> of the built page) is parsed as a classic script with acorn. The top-level statements
//    are split in two groups:
//    - function declarations: hoisted, so their position does not matter. The two pages must declare
//      the same set of names, no name twice, and each function must have an identical syntax tree;
//    - every other top-level statement (let/const/class declarations, expressions, event wiring,
//      start-up calls, try blocks, even a lone `;`): same statements, identical syntax trees, in the
//      same order.
//    Syntax trees are compared on every property except source positions (start, end, loc), so any
//    change to an identifier, operator, literal (including how it is written, its `raw` text) or the
//    structure is a difference; whitespace, line breaks, comments and redundant parentheses are not.
//    In addition every comment of the old script must still be there (new comments are allowed).
// 2. Styles. Both <style> sheets are tokenized (web/tools/lib/css.mjs). After dropping comments,
//    turning each whitespace run into one space and removing whitespace next to { } ; and at the ends,
//    the two token sequences must be identical. Rules are compared one by one, so a missing, added,
//    changed or reordered rule is reported with its location. Comments must be kept as for scripts.
// 3. Page. With the contents of <style> and of inline <script> elements replaced by placeholders, the
//    two pages must be byte-for-byte identical; this covers the markup and the external script tags.
import fs from 'node:fs';
import path from 'node:path';
import {execFileSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {createRequire} from 'node:module';
import {rawTextElements, skeleton, lineColumn} from './lib/html.mjs';
import * as css from './lib/css.mjs';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const require = createRequire(import.meta.url);

function loadAcorn() {
  try {
    return require('acorn');
  } catch {
    throw new Error('acorn is not installed: run `make web-deps` (npm ci) first');
  }
}

// ---------------------------------------------------------------- generic helpers

const POSITION_KEYS = new Set(['start', 'end', 'loc', 'range']);

// The syntax tree without positions, as plain data.
function canonical(node) {
  if (Array.isArray(node)) return node.map(canonical);
  if (node === null || typeof node !== 'object') return typeof node === 'bigint' ? String(node) : node;
  const out = {};
  for (const key of Object.keys(node).sort()) {
    if (POSITION_KEYS.has(key)) continue;
    if (key === 'value' && node.regex) continue; // a RegExp object; `regex` and `raw` describe it
    out[key] = canonical(node[key]);
  }
  return out;
}
const fingerprint = node => JSON.stringify(canonical(node));

// First place where two syntax trees differ: {path, before, after} with the innermost nodes that
// carry a position, or null when they are identical.
function firstDifference(a, b, at = '', na = a, nb = b) {
  const hasPos = x => x && typeof x === 'object' && typeof x.start === 'number';
  if (hasPos(a)) na = a;
  if (hasPos(b)) nb = b;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b)) return {path: at, detail: 'a list on one side only', before: na, after: nb};
    for (let i = 0; i < Math.min(a.length, b.length); i++) {
      const d = firstDifference(a[i], b[i], `${at}[${i}]`, na, nb);
      if (d) return d;
    }
    if (a.length !== b.length) return {path: at, detail: `${a.length} item(s) before, ${b.length} after`, before: na, after: nb};
    return null;
  }
  if (a && b && typeof a === 'object' && typeof b === 'object') {
    // acorn lists a node's children in source order; keep that order so the first difference is the
    // first one in the text.
    const keys = [...new Set([...Object.keys(a), ...Object.keys(b)])].filter(k => !POSITION_KEYS.has(k));
    for (const key of keys) {
      if (key === 'value' && (a.regex || b.regex)) continue;
      const d = firstDifference(a[key], b[key], at ? `${at}.${key}` : key, na, nb);
      if (d) return d;
    }
    return null;
  }
  const same = typeof a === 'bigint' || typeof b === 'bigint' ? String(a) === String(b) : Object.is(a, b);
  if (same) return null;
  const show = x => x && typeof x === 'object' ? (x.type || 'a node') : x === undefined ? 'nothing' : JSON.stringify(String(x));
  return {path: at, detail: `${show(a)} before, ${show(b)} after`, before: na, after: nb};
}

// Longest common subsequence alignment of two lists of keys: a list of [i, j] pairs where either side
// may be null (an item only on that side).
function align(left, right) {
  const n = left.length, m = right.length;
  const table = Array.from({length: n + 1}, () => new Uint32Array(m + 1));
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      table[i][j] = left[i] === right[j] ? table[i + 1][j + 1] + 1 : Math.max(table[i + 1][j], table[i][j + 1]);
    }
  }
  const out = [];
  let i = 0, j = 0;
  while (i < n || j < m) {
    if (i < n && j < m && left[i] === right[j]) { out.push([i++, j++]); continue; }
    if (j >= m || (i < n && table[i + 1][j] >= table[i][j + 1])) out.push([i++, null]);
    else out.push([null, j++]);
  }
  return out;
}

const preview = (text, length = 100) => {
  const flat = text.replace(/\s+/g, ' ').trim();
  return flat.length > length ? flat.slice(0, length - 1) + '…' : flat;
};

// ---------------------------------------------------------------- locations

// Where an offset of a page's element content lies: page line:column, and file:line when the content
// is known to come from the given source parts.
function locator(page, contentStart, parts) {
  return offset => {
    const {line, column} = lineColumn(page, contentStart + offset);
    let where = `page ${line}:${column}`;
    const part = parts?.find(p => p.start <= offset && offset <= p.end);
    if (part) where += ` (${part.file}:${lineColumn(part.text, offset - part.start).line})`;
    return where;
  };
}

// ---------------------------------------------------------------- scripts

function parseScript(acorn, code, label) {
  const comments = [];
  try {
    const ast = acorn.parse(code, {ecmaVersion: 'latest', sourceType: 'script', onComment: comments});
    return {ast, comments};
  } catch (error) {
    const {line, column} = error.loc || {};
    throw new Error(`${label}: the script does not parse (${error.message.replace(/ \(\d+:\d+\)$/, '')}) at script line ${line}:${column + 1}`);
  }
}

function describe(node, code) {
  if (node.type === 'FunctionDeclaration') return `function ${node.id.name}`;
  if (node.type === 'VariableDeclaration') return `${node.kind} ${node.declarations.map(d => code.slice(d.id.start, d.id.end)).join(', ')}`;
  return preview(code.slice(node.start, node.end), 70);
}

function compareScripts(acorn, before, after) {
  const differences = [];
  const b = parseScript(acorn, before.code, 'before'), a = parseScript(acorn, after.code, 'after');
  const split = ast => {
    const functions = new Map(), duplicates = [], statements = [];
    for (const node of ast.body) {
      if (node.type === 'FunctionDeclaration') {
        if (functions.has(node.id.name)) duplicates.push(node); else functions.set(node.id.name, node);
      } else statements.push(node);
    }
    return {functions, duplicates, statements};
  };
  const sb = split(b.ast), sa = split(a.ast);
  for (const [side, s, src] of [['before', sb, before], ['after', sa, after]]) {
    for (const node of s.duplicates) {
      differences.push(`function ${node.id.name} is declared twice in the ${side} script: ${src.at(s.functions.get(node.id.name).start)} and ${src.at(node.start)}`);
    }
  }
  // Function declarations: same set, identical trees.
  let sameFunctions = 0;
  for (const [name, node] of sb.functions) {
    const other = sa.functions.get(name);
    if (!other) { differences.push(`function ${name} is missing from the built script (before: ${before.at(node.start)})`); continue; }
    const d = firstDifference(node, other);
    if (d) differences.push(`function ${name} differs at ${d.path || 'its root'}: ${d.detail}; before ${before.at(d.before.start)} "${preview(before.code.slice(d.before.start, d.before.end), 60)}", after ${after.at(d.after.start)} "${preview(after.code.slice(d.after.start, d.after.end), 60)}"`);
    else sameFunctions++;
  }
  for (const [name, node] of sa.functions) {
    if (!sb.functions.has(name)) differences.push(`function ${name} is new in the built script (after: ${after.at(node.start)})`);
  }
  // Other statements: identical trees in the same order.
  const kb = sb.statements.map(fingerprint), ka = sa.statements.map(fingerprint);
  const pairs = align(kb, ka);
  let sameStatements = 0;
  for (let p = 0; p < pairs.length; p++) {
    const [i, j] = pairs[p];
    if (i !== null && j !== null) { sameStatements++; continue; }
    const next = pairs[p + 1];
    if (i !== null && next && next[0] === null && next[1] !== null) { // a changed statement
      const nb = sb.statements[i], na = sa.statements[next[1]];
      const d = firstDifference(nb, na);
      differences.push(`top-level statement #${i + 1} (${describe(nb, before.code)}) differs from built statement #${next[1] + 1} at ${d?.path || 'its root'}: ${d?.detail || 'different statement'}; before ${before.at(nb.start)}, after ${after.at(na.start)}`);
      p++;
      continue;
    }
    if (i !== null) {
      const node = sb.statements[i];
      differences.push(`top-level statement #${i + 1} (${describe(node, before.code)}) is missing or out of order in the built script (before: ${before.at(node.start)})`);
    } else {
      const node = sa.statements[j];
      differences.push(`built top-level statement #${j + 1} (${describe(node, after.code)}) is new or out of order (after: ${after.at(node.start)})`);
    }
  }
  // Comments: every old comment is still there.
  const kept = new Map();
  for (const c of a.comments) { const key = c.type + ':' + c.value; kept.set(key, (kept.get(key) || 0) + 1); }
  let missingComments = 0;
  for (const c of b.comments) {
    const key = c.type + ':' + c.value;
    if (kept.get(key)) kept.set(key, kept.get(key) - 1);
    else { missingComments++; differences.push(`comment "${preview(c.value, 60)}" is missing from the built script (before: ${before.at(c.start)})`); }
  }
  const added = [...kept.values()].reduce((n, v) => n + v, 0);
  return {
    differences,
    summary: [
      `function declarations: ${sb.functions.size} before, ${sa.functions.size} after; ${sameFunctions} identical`,
      `other top-level statements: ${sb.statements.length} before, ${sa.statements.length} after; ${sameStatements} identical and in the same order`,
      `comments: ${b.comments.length - missingComments} of ${b.comments.length} kept, ${added} added`,
    ],
  };
}

// ---------------------------------------------------------------- styles

function compareStyles(before, after) {
  const differences = [];
  const tb = css.tokenize(before.code), ta = css.tokenize(after.code);
  const rb = css.rules(tb), ra = css.rules(ta);
  const label = r => r.path.length > 1 ? r.path.slice(0, -1).join(' > ') + ' > ' + preview(r.text, 80) : preview(r.text, 80);
  const pairs = align(rb.map(r => r.text), ra.map(r => r.text));
  let same = 0;
  for (let p = 0; p < pairs.length; p++) {
    const [i, j] = pairs[p];
    if (i !== null && j !== null) { same++; continue; }
    const next = pairs[p + 1];
    if (i !== null && next && next[0] === null && next[1] !== null) {
      differences.push(`style rule #${i + 1} changed: "${label(rb[i])}" (before: ${before.at(rb[i].start)}) became "${label(ra[next[1]])}" (after: ${after.at(ra[next[1]].start)})`);
      p++;
      continue;
    }
    if (i !== null) differences.push(`style rule #${i + 1} "${label(rb[i])}" is missing or out of order in the built sheet (before: ${before.at(rb[i].start)})`);
    else differences.push(`built style rule #${j + 1} "${label(ra[j])}" is new or out of order (after: ${after.at(ra[j].start)})`);
  }
  const flat = tokens => css.normalize(tokens).map(t => t.type + ':' + t.text).join('\u0000');
  const identical = flat(tb) === flat(ta);
  if (!identical && !differences.length) differences.push('the style sheets differ outside any rule (stray tokens between rules)');
  const kept = new Map();
  for (const c of css.comments(ta)) kept.set(c.text, (kept.get(c.text) || 0) + 1);
  let missing = 0;
  const original = css.comments(tb);
  for (const c of original) {
    if (kept.get(c.text)) kept.set(c.text, kept.get(c.text) - 1);
    else { missing++; differences.push(`style comment ${preview(c.text, 60)} is missing from the built sheet (before: ${before.at(c.start)})`); }
  }
  return {
    differences,
    summary: [
      `rules: ${rb.length} before, ${ra.length} after; ${same} identical and in the same order`,
      `normalized token sequences ${identical ? 'identical' : 'differ'} (${css.normalize(tb).length} tokens before, ${css.normalize(ta).length} after)`,
      `comments: ${original.length - missing} of ${original.length} kept, ${[...kept.values()].reduce((n, v) => n + v, 0)} added`,
    ],
  };
}

// ---------------------------------------------------------------- page skeleton

function compareSkeletons(beforePage, afterPage) {
  const differences = [];
  const sb = skeleton(beforePage), sa = skeleton(afterPage);
  const lb = sb.text.split('\n'), la = sa.text.split('\n');
  if (sb.text !== sa.text) {
    const pairs = align(lb, la);
    let shown = 0;
    for (const [i, j] of pairs) {
      if (i !== null && j !== null) continue;
      if (++shown > 20) { differences.push('… more page differences not shown'); break; }
      if (i !== null) differences.push(`page line ${i + 1} of the old page (outside style and script contents) is missing: "${preview(lb[i], 100)}"`);
      else differences.push(`page line ${j + 1} of the built page (outside style and script contents) is new: "${preview(la[j], 100)}"`);
    }
    if (!shown) differences.push('the pages differ outside style and script contents (line breaks only)');
  }
  const external = s => s.elements.filter(e => e.kind === 'external').map(e => e.open);
  const eb = external(sb), ea = external(sa);
  return {
    differences,
    summary: [
      `outside style and inline script contents: ${sb.text === sa.text ? 'identical' : 'different'} (${sb.text.length} bytes)`,
      `external scripts: ${eb.join(' ')}${JSON.stringify(eb) === JSON.stringify(ea) ? ' (unchanged)' : '; built page: ' + ea.join(' ')}`,
      `inline scripts: ${sb.elements.filter(e => e.kind === 'inline').length} before, ${sa.elements.filter(e => e.kind === 'inline').length} after`,
    ],
  };
}

// ---------------------------------------------------------------- whole check

function pick(page, kind, which) {
  const list = rawTextElements(page).filter(e => e.kind === kind);
  if (!list.length) throw new Error(`no ${kind === 'style' ? '<style>' : 'inline <script>'} element`);
  return which === 'last' ? list[list.length - 1] : list[0];
}

// `sources`: {styles: {text, parts}, legacy: {text, parts}} as assembled from web/src, used to map
// built-page locations back to files when the built page contains exactly these texts.
export function verifyPages(beforePage, afterPage, {sources = null} = {}) {
  const acorn = loadAcorn();
  const sections = [];
  const stylesB = pick(beforePage, 'style'), stylesA = pick(afterPage, 'style');
  const scriptB = pick(beforePage, 'inline'), scriptA = pick(afterPage, 'inline', 'last');
  // The element holds the assembled text, surrounded by nothing but the skeleton's line breaks.
  const partsFor = (element, source) => {
    const at = source ? element.content.indexOf(source.text) : -1;
    if (at < 0 || element.content.slice(0, at).trim() || element.content.slice(at + source.text.length).trim()) return null;
    return source.parts.map(p => ({...p, start: p.start + at, end: p.end + at, text: source.text.slice(p.start, p.end)}));
  };
  const side = (page, element, parts) => ({code: element.content, at: locator(page, element.contentStart, parts)});
  const scriptParts = partsFor(scriptA, sources?.legacy), styleParts = partsFor(stylesA, sources?.styles);
  sections.push({name: 'script', ...compareScripts(acorn, side(beforePage, scriptB), side(afterPage, scriptA, scriptParts))});
  sections.push({name: 'styles', ...compareStyles(side(beforePage, stylesB), side(afterPage, stylesA, styleParts))});
  sections.push({name: 'page', ...compareSkeletons(beforePage, afterPage)});
  const notes = [];
  if (sources && !scriptParts) notes.push('the built legacy script is not the one assembled from the sources; locations refer to the page only');
  if (sources && !styleParts) notes.push('the built style sheet is not the one assembled from the sources; locations refer to the page only');
  return {equivalent: sections.every(s => !s.differences.length), sections, notes};
}

export function formatReport(result, {before, after}) {
  const lines = [`before: ${before}`, `after:  ${after}`];
  for (const note of result.notes) lines.push(`note: ${note}`);
  for (const s of result.sections) {
    lines.push('', `[${s.name}] ${s.differences.length ? s.differences.length + ' difference(s)' : 'equivalent'}`);
    for (const line of s.summary) lines.push(`  ${line}`);
    for (const d of s.differences) lines.push(`  ✗ ${d}`);
  }
  lines.push('', result.equivalent ? 'RESULT: equivalent' : 'RESULT: NOT equivalent');
  return lines.join('\n');
}

// ---------------------------------------------------------------- command line

function parseArgs(argv) {
  const args = {beforeRef: 'tatai-v1', before: null, after: path.join(ROOT, 'assets/dashboard.html'), src: path.join(ROOT, 'web/src'), quiet: false};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i], value = () => { if (i + 1 >= argv.length) throw new Error(`${a} needs a value`); return argv[++i]; };
    if (a === '--before') args.before = value();
    else if (a === '--before-ref') args.beforeRef = value();
    else if (a === '--after') args.after = value();
    else if (a === '--src') args.src = value();
    else if (a === '--quiet') args.quiet = true;
    else if (a === '--help' || a === '-h') { console.log(fs.readFileSync(fileURLToPath(import.meta.url), 'utf8').split('\n').slice(1, 13).join('\n').replace(/^\/\/ ?/gm, '')); process.exit(0); }
    else throw new Error(`unknown argument ${a}`);
  }
  return args;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  let beforePage, beforeLabel;
  if (args.before) {
    beforePage = fs.readFileSync(args.before, 'utf8');
    beforeLabel = args.before;
  } else {
    try {
      beforePage = execFileSync('git', ['show', `${args.beforeRef}:assets/dashboard.html`], {cwd: ROOT, encoding: 'utf8', maxBuffer: 64 << 20, stdio: ['ignore', 'pipe', 'pipe']});
    } catch (error) {
      throw new Error(`cannot read assets/dashboard.html at ${args.beforeRef} (${String(error.stderr || error.message).trim()}); pass --before FILE`);
    }
    beforeLabel = `git ${args.beforeRef}:assets/dashboard.html`;
  }
  const afterPage = fs.readFileSync(args.after, 'utf8');
  let sources = null;
  try {
    const {assemble} = require('./assemble.cjs');
    const page = assemble({src: args.src});
    sources = {styles: {text: page.styles, parts: page.parts.styles}, legacy: {text: page.legacy, parts: page.parts.legacy}};
  } catch {
    sources = null; // no usable sources: report page locations only
  }
  const result = verifyPages(beforePage, afterPage, {sources});
  const size = text => Buffer.byteLength(text) + ' bytes';
  const shown = path.relative(ROOT, path.resolve(args.after));
  const afterLabel = shown.startsWith('..') ? path.resolve(args.after) : shown;
  const report = formatReport(result, {before: `${beforeLabel} (${size(beforePage)})`, after: `${afterLabel} (${size(afterPage)})`});
  if (!args.quiet || !result.equivalent) console.log(report);
  process.exitCode = result.equivalent ? 0 : 1;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch(error => { console.error(`verify-split: ${error.message}`); process.exitCode = 2; });
}
