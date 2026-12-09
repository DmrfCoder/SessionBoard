// The split-equivalence check (web/tools/verify-split.mjs) must accept a page whose only changes are
// layout and the position of function declarations, and must report, with a location, every change to a
// literal, to the order of other top-level statements, to a style rule, to the markup or to a comment.
// Needs acorn from node_modules (`make web-deps`); skipped without it.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {createRequire} from 'node:module';
import {test} from 'node:test';
import {fileURLToPath} from 'node:url';

const require = createRequire(import.meta.url);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const {assemble, SRC} = require('../web/tools/assemble.cjs');
const {verifyPages} = await import('../web/tools/verify-split.mjs');

let skip = false;
try { require.resolve('acorn'); } catch { skip = 'acorn is not installed (node_modules missing); run `make web-deps` to include these tests'; }

const base = assemble();
const page = base.html;
const sources = {styles: {text: base.styles, parts: base.parts.styles}, legacy: {text: base.legacy, parts: base.parts.legacy}};

const differences = result => result.sections.flatMap(s => s.differences.map(d => `[${s.name}] ${d}`));
function replaceOnce(text, from, to) {
  const at = text.indexOf(from);
  assert.ok(at >= 0 && text.indexOf(from, at + 1) < 0, `fixture text must occur exactly once: ${from}`);
  return text.slice(0, at) + to + text.slice(at + from.length);
}
function assertEquivalent(after, message) {
  const result = verifyPages(page, after);
  assert.equal(result.equivalent, true, `${message}\n${differences(result).join('\n')}`);
}
function assertReported(after, section, pattern) {
  const result = verifyPages(page, after);
  assert.equal(result.equivalent, false, 'the change must be reported');
  const found = result.sections.find(s => s.name === section).differences;
  assert.ok(found.some(d => pattern.test(d)), `expected a ${section} difference matching ${pattern}, got:\n${differences(result).join('\n')}`);
  return found;
}

test('a page is equivalent to itself, section by section', {skip}, () => {
  const result = verifyPages(page, page, {sources});
  assert.equal(result.equivalent, true, differences(result).join('\n'));
  assert.deepEqual(result.sections.map(s => s.name), ['script', 'styles', 'page']);
  assert.deepEqual(result.notes, []);
});

test('changing one literal is reported where it happened', {skip}, () => {
  const found = assertReported(replaceOnce(page, 'setInterval(loadModels,300000);', 'setInterval(loadModels,300001);'),
    'script', /statement #\d+ \(setInterval\(loadModels,300000\);\) differs .*"300000" before, "300001" after; before page \d+:\d+, after page \d+:\d+/);
  assert.equal(found.length, 1);
  // Inside a function: the function, the path to the literal and both positions.
  assertReported(replaceOnce(page, "return '已完成'\n}", "return '已完成 '\n}"),
    'script', /^function taskStatusLabel differs at body\.body\[\d+\]\.argument\.value: "已完成" before, "已完成 " after; before page \d+:\d+ .*after page \d+:\d+/);
  // Same value, different spelling: still a change to the literal.
  assertReported(replaceOnce(page, 'setInterval(loadModels,300000);', 'setInterval(loadModels,3e5);'), 'script', /"300000" before, "3e5" after/);
});

test('swapping two top-level statements that are not function declarations is reported', {skip}, () => {
  const approveBinding = "$('approve').addEventListener('click',()=>decide('accept'));";
  const declineBinding = "$('decline').addEventListener('click',()=>decide('decline'));";
  const swapped = replaceOnce(page, approveBinding + '\n' + declineBinding, declineBinding + '\n' + approveBinding);
  const found = assertReported(swapped, 'script', /approve.*is missing or out of order .*before: page \d+:\d+/);
  assert.ok(found.some(d => /new or out of order \(after: page \d+:\d+/.test(d)), found.join('\n'));
  // A declaration moved before an event binding that preceded it is a reorder too ...
  const declaration = 'const legacyApprovalAttempts=new Map();\n';
  const withoutDeclaration = replaceOnce(page, declaration, '');
  const promptBinding = "$('prompt').addEventListener('keydown',";
  const moved = replaceOnce(withoutDeclaration, promptBinding, declaration + promptBinding);
  assertReported(moved, 'script', /\((const legacyApprovalAttempts|\$\('prompt'\)\.addEventListener\('keydown'.*)\) is missing or out of order/);
  // ... while moving it across function declarations only is not.
  const confirmationDeclarations = 'const confirmationResolutions=new Map(),confirmationSettingWrites=new Map();';
  assertEquivalent(replaceOnce(withoutDeclaration, confirmationDeclarations, declaration + confirmationDeclarations),
    'only function declarations lie between the old and the new position');
});

test('moving function declarations, regrouping files and re-laying out code keep the page equivalent', {skip}, () => {
  // Move one function to the very end of the script and another to the front.
  const fn = page.slice(page.indexOf('function taskStatusLabel('), page.indexOf('\n}\n', page.indexOf('function taskStatusLabel(')) + 2);
  const head = '<script>\n';
  const legacyAt = page.lastIndexOf(head) + head.length;
  let moved = page.slice(0, legacyAt) + fn + '\n' + page.slice(legacyAt).replace(fn, '');
  const fn2 = moved.slice(moved.indexOf('function landedCount('), moved.indexOf('\n}\n', moved.indexOf('function landedCount(')) + 2);
  moved = moved.replace(fn2, '').replace('\n</script></body></html>', '\n' + fn2 + '\n</script></body></html>');
  assertEquivalent(moved, 'function declarations may move');
  // Layout: line breaks and indentation between statements and around braces, comments added.
  const relaid = replaceOnce(page, "if(outer?.aborted)abort();\n    else", "if(outer?.aborted)abort();\n\n        // a new comment\n else");
  assertEquivalent(relaid, 'whitespace and new comments are not differences');
  const sheet = replaceOnce(page, '.cli-badge{background:#e8f1fa;', '.cli-badge {\n  background:#e8f1fa;');
  assertEquivalent(sheet, 'whitespace next to braces and semicolons is not a difference in style sheets');
});

test('deleting, changing or reordering a style rule is reported', {skip}, () => {
  const rule = '.cli-badge{background:#e8f1fa;color:#18558a;border:1px solid #c9def3}\n';
  assertReported(replaceOnce(page, rule, ''), 'styles', /style rule #\d+ "\.cli-badge\{background:#e8f1fa;color:#18558a;border:1px solid #c9def3\}" is missing .*before: page \d+:\d+/);
  assertReported(replaceOnce(page, '.cli-badge{background:#e8f1fa;', '.cli-badge{background:#e8f1fb;'), 'styles', /style rule #\d+ changed: "\.cli-badge\{background:#e8f1fa.*" \(before: page \d+:\d+\) became "\.cli-badge\{background:#e8f1fb/);
  const app = '.app-badge{background:#eef3f7;color:#44596d;border:1px solid #d5e0ea}\n';
  assertReported(replaceOnce(replaceOnce(page, rule, ''), app, app + rule), 'styles', /out of order/);
  // Whitespace inside a selector or a value is significant: a descendant combinator appears.
  assertReported(replaceOnce(page, '.cli-badge{', '.cli -badge{'), 'styles', /changed/);
  // A rule inside a media query.
  assertReported(replaceOnce(page, '  .sidebar{border:0;background:var(--bg-surface)}\n', ''), 'styles', /@media\(max-width:760px\) > \.sidebar\{border:0;background:var\(--bg-surface\)\}/);
});

test('markup, external scripts and comments are checked', {skip}, () => {
  assertReported(replaceOnce(page, '<title>Tower</title>', '<title>OtherTitle</title>'), 'page', /page line \d+ .*is new: "<title>OtherTitle<\/title>"/);
  assertReported(replaceOnce(page, '<script src="/assets/vendor/purify.min.js"></script>', '<script src="/assets/vendor/purify.js"></script>'), 'page', /purify\.js/);
  assertReported(replaceOnce(page, '// Keep the deadline active until the JSON has arrived.', '// Keep the deadline.'), 'script', /comment "Keep the deadline active until the JSON has arrived\..*" is missing .*before: page \d+:\d+/);
  assertReported(replaceOnce(page, '/* ================= SHELL & SIDEBAR ================= */', ''), 'styles', /style comment .*SHELL & SIDEBAR.* is missing/);
});

test('a missing, added or duplicated function is reported', {skip}, () => {
  assertReported(replaceOnce(page, 'function taskStatusLabel(', 'function taskStatusLabel2('), 'script', /function taskStatusLabel is missing/);
  assertReported(replaceOnce(page, 'function taskStatusLabel(', 'function taskStatusLabel2('), 'script', /function taskStatusLabel2 is new/);
  const fn = page.slice(page.indexOf('function landedCount('), page.indexOf('\n}\n', page.indexOf('function landedCount(')) + 2);
  assertReported(page.replace('\n</script></body></html>', '\n' + fn + '\n</script></body></html>'), 'script', /function landedCount is declared twice in the after script/);
});

test('differences in a page built from the sources are located as file:line', {skip}, () => {
  const copy = fs.mkdtempSync(path.join(os.tmpdir(), 'verify-split-'));
  try {
    fs.cpSync(SRC, copy, {recursive: true});
    const file = path.join(copy, 'legacy', 'boot.js');
    fs.writeFileSync(file, fs.readFileSync(file, 'utf8').replace('setInterval(loadModels,300000);', 'setInterval(loadModels,300001);'));
    const built = assemble({src: copy});
    const result = verifyPages(page, built.html, {sources: {styles: {text: built.styles, parts: built.parts.styles}, legacy: {text: built.legacy, parts: built.parts.legacy}}});
    const found = result.sections.find(s => s.name === 'script').differences;
    assert.equal(found.length, 1, found.join('\n'));
    const line = fs.readFileSync(file, 'utf8').split('\n').findIndex(l => l.includes('300001')) + 1;
    assert.match(found[0], new RegExp(`after page \\d+:\\d+ \\(legacy/boot\\.js:${line}\\)`));
  } finally {
    fs.rmSync(copy, {recursive: true, force: true});
  }
});

test('the command line exits 0 when equivalent and 1 with a report otherwise', {skip}, async () => {
  const {execFileSync} = await import('node:child_process');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'verify-split-cli-'));
  try {
    const before = path.join(dir, 'before.html'), after = path.join(dir, 'after.html');
    fs.writeFileSync(before, page);
    fs.writeFileSync(after, page);
    const ok = execFileSync(process.execPath, [path.join(ROOT, 'web/tools/verify-split.mjs'), '--before', before, '--after', after], {encoding: 'utf8'});
    assert.match(ok, /RESULT: equivalent/);
    fs.writeFileSync(after, replaceOnce(page, 'setInterval(loadModels,300000);', 'setInterval(loadModels,300001);'));
    assert.throws(() => execFileSync(process.execPath, [path.join(ROOT, 'web/tools/verify-split.mjs'), '--before', before, '--after', after], {encoding: 'utf8', stdio: 'pipe'}),
      error => error.status === 1 && /RESULT: NOT equivalent/.test(error.stdout));
  } finally {
    fs.rmSync(dir, {recursive: true, force: true});
  }
});
