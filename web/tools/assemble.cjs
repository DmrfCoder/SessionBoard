// Assemble the board page from web/src: the skeleton (index.html) with the style sheets and the legacy
// scripts concatenated in manifest order. Shared by the build (web/build.mjs), the equivalence check
// (web/tools/verify-split.mjs) and the frontend test harness (tests/harness/frontend.cjs).
// CommonJS and dependency-free, so `make test` can use it without node_modules.
'use strict';
const fs = require('node:fs');
const path = require('node:path');

const SRC = path.resolve(__dirname, '..', 'src');

// Placeholders in index.html; each one stands alone on its line.
const PLACEHOLDERS = {styles: '<!-- build:styles -->', legacy: '<!-- build:legacy -->', modules: '<!-- build:modules -->'};

function readManifest(src = SRC) {
  const manifest = JSON.parse(fs.readFileSync(path.join(src, 'manifest.json'), 'utf8'));
  for (const key of ['styles', 'legacy']) {
    const list = manifest[key];
    if (!Array.isArray(list) || !list.length) throw new Error(`manifest.json: "${key}" must list files`);
    if (new Set(list).size !== list.length) throw new Error(`manifest.json: "${key}" lists a file twice`);
  }
  if (manifest.modules !== undefined && (typeof manifest.modules !== 'string' || !manifest.modules)) {
    throw new Error('manifest.json: "modules" must name the entry module (relative to web/src)');
  }
  return manifest;
}

function readPart(src, dir, file) {
  const text = fs.readFileSync(path.join(src, dir, file), 'utf8');
  if (!text.endsWith('\n') || text.endsWith('\n\n')) throw new Error(`${dir}/${file} must end with exactly one newline`);
  if (text.includes('\r')) throw new Error(`${dir}/${file} must use \\n line endings`);
  return text.slice(0, -1);
}

// Files joined with a line break; `parts` records where each file landed.
function join(src, dir, files) {
  let text = '';
  const parts = [];
  for (const [n, file] of files.entries()) {
    if (n) text += '\n';
    const content = readPart(src, dir, file);
    parts.push({file: dir + '/' + file, start: text.length, end: text.length + content.length});
    text += content;
  }
  return {text, parts};
}

// The legacy scripts named in `files` (any order), joined in manifest order. Used by tests that load
// only some of the legacy code.
function legacySubset(files, src = SRC) {
  const manifest = readManifest(src);
  const wanted = new Set(files);
  for (const file of wanted) if (!manifest.legacy.includes(file)) throw new Error(`not a legacy file in manifest.json: ${file}`);
  return join(src, 'legacy', manifest.legacy.filter(file => wanted.has(file))).text;
}

// Replace each placeholder of the skeleton by its text. The modules placeholder is a whole line: it
// becomes an inline <script> with the bundle, or disappears when there is no bundle (tests).
function fill(skeleton, texts) {
  const found = [];
  for (const [name, marker] of Object.entries(PLACEHOLDERS)) {
    const at = skeleton.indexOf(marker);
    if (at < 0) {
      if (name === 'modules') continue;
      throw new Error(`index.html lacks the ${marker} placeholder`);
    }
    if (skeleton.indexOf(marker, at + 1) >= 0) throw new Error(`index.html has the ${marker} placeholder twice`);
    let end = at + marker.length, text = texts[name];
    if (name === 'modules') {
      if (skeleton[at - 1] !== '\n' || skeleton[end] !== '\n') throw new Error(`${marker} must stand on its own line`);
      end += 1;
      text = text === null ? '' : '<script>' + text + '</script>\n';
    }
    found.push({at, end, text});
  }
  found.sort((a, b) => a.at - b.at);
  let html = '', pos = 0;
  for (const f of found) { html += skeleton.slice(pos, f.at) + f.text; pos = f.end; }
  return {html: html + skeleton.slice(pos), hasModules: found.length === 3};
}

// Text inside <style> or <script> must not end the element early or switch the HTML tokenizer into
// its escaped script states.
function checkRawText(name, text, element) {
  const bad = element === 'style' ? /<\/style/i : /<\/script|<!--|<script/i;
  const hit = bad.exec(text);
  if (hit) throw new Error(`the ${name} contain "${hit[0]}", which would break their <${element}> element`);
}

// The page. `modules` is the bundled module script, or null when there is none (before the bundle is
// built, and in tests).
function assemble({src = SRC, modules = null} = {}) {
  const manifest = readManifest(src);
  const skeleton = fs.readFileSync(path.join(src, 'index.html'), 'utf8');
  const styles = join(src, 'styles', manifest.styles);
  const legacy = join(src, 'legacy', manifest.legacy);
  checkRawText('style sheets', styles.text, 'style');
  checkRawText('legacy scripts', legacy.text, 'script');
  if (modules !== null) checkRawText('bundled modules', modules, 'script');
  const {html, hasModules} = fill(skeleton, {styles: styles.text, legacy: legacy.text, modules});
  if (hasModules !== Boolean(manifest.modules)) {
    throw new Error(`manifest.json ${manifest.modules ? 'names an entry module' : 'names no entry module'} but index.html ${hasModules ? 'has' : 'lacks'} the ${PLACEHOLDERS.modules} placeholder`);
  }
  return {
    html,
    manifest,
    hasModules,
    styles: styles.text,
    legacy: legacy.text,
    parts: {styles: styles.parts, legacy: legacy.parts},
  };
}

module.exports = {SRC, PLACEHOLDERS, readManifest, legacySubset, assemble};
