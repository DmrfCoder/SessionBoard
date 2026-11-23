#!/usr/bin/env node
// Build the board page from web/src into one self-contained file (default: assets/dashboard.html), or the
// relay web shell into a directory (default: build/shell; see buildShell below).
//
//   node web/build.mjs [--out FILE]
//   node web/build.mjs --shell [--out DIR]
//
// The skeleton web/src/index.html gets, in the order of web/src/manifest.json:
// - the style sheets (web/src/styles), concatenated into its <style>;
// - the ES modules (web/src, entry "modules" of the manifest), bundled by esbuild into one IIFE in an
//   inline <script> that runs right before the legacy scripts and sets up the global bridge `Tatai`;
// - the legacy scripts (web/src/legacy), concatenated into one classic <script>, so they keep sharing
//   one scope exactly as before the split.
//
// Nothing is minified: the legacy scripts share one scope and must keep every name, and an unminified
// page stays readable in the browser's developer tools and in diffs. The output depends only on the
// sources and the pinned esbuild version (no timestamps, no absolute paths), so building twice gives
// identical bytes.
import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {createRequire} from 'node:module';
import {createHash} from 'node:crypto';

const require = createRequire(import.meta.url);
const {assemble, readManifest, SRC, PLACEHOLDERS} = require('./tools/assemble.cjs');
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

// Syntax the bundle may use: no newer than the legacy scripts already need (optional chaining).
export const MODULE_TARGET = 'es2020';

async function loadEsbuild() {
  try {
    return await import('esbuild');
  } catch {
    throw new Error('esbuild is not installed: run `make web-deps` (npm ci) first');
  }
}

// The modules under web/src as one IIFE. `entry` is bridge.js for the local page, shell.js for the relay shell.
export async function bundleModules({src = SRC, entry = readManifest(src).modules} = {}) {
  const esbuild = await loadEsbuild();
  const result = await esbuild.build({
    entryPoints: [path.join(src, entry)],
    absWorkingDir: ROOT,
    bundle: true,
    format: 'iife',
    platform: 'browser',
    target: MODULE_TARGET,
    charset: 'utf8',
    // ES modules are strict; the bundle is a classic script of its own, so say so (the legacy scripts
    // are a separate <script> and stay as they were).
    banner: {js: "'use strict';"},
    legalComments: 'none',
    minify: false,
    sourcemap: false,
    write: false,
    logLevel: 'silent',
  });
  return result.outputFiles[0].text;
}

export async function build({src = SRC} = {}) {
  const manifest = readManifest(src);
  const modules = manifest.modules ? await bundleModules({src, entry: manifest.modules}) : null;
  return assemble({src, modules}).html;
}

// ----- the relay web shell (web/build.mjs --shell) --------------------------------------------------------
//
// The same page for the relay's domain (docs/design/relay-web-shell.md). Specification 16.10 requires a
// strict CSP there (no inline script or style), so nothing is inlined: index.html links one style sheet,
// the two vendor scripts, the shell's module bundle (web/src/shell.js, which brings the relay transport and
// the pairing page) and the legacy scripts, each a file under /assets/ named after its content hash and
// linked with an integrity="sha256-..." attribute, so the hash of index.html pins all of them. The
// output is a directory (not committed; never under assets/, which the installer ships) with:
//   index.html, assets/*, licenses/*   the files to serve
//   csp.txt                            the Content-Security-Policy header to send with every response
//   SHA256SUMS                         `sha256sum -c` format: every served file and its SHA-256
//   files.json                         the same list with sizes, plus the CSP, for publishing hashes
// Building twice gives identical bytes.

export const SHELL_CSP = [
  "default-src 'none'", "script-src 'self'", "style-src 'self'", "img-src 'self' blob: data:",
  "connect-src 'self' wss://<relay-host>", "manifest-src 'self'", "object-src 'none'", "base-uri 'none'",
  "form-action 'none'", "frame-ancestors 'none'",
].join('; ');

const VENDOR = [['marked.umd.js', 'marked'], ['purify.min.js', 'purify']];
const VENDOR_LICENSES = ['marked.LICENSE', 'dompurify.LICENSE', 'dompurify.LICENSE-MPL'];

const sha256 = (data) => createHash('sha256').update(data).digest('hex');
const hashedName = (stem, ext, data) => `${stem}-${sha256(data).slice(0, 16)}${ext}`;

function replaceOnce(text, find, replacement, what) {
  const at = text.indexOf(find);
  if (at < 0 || text.indexOf(find, at + 1) >= 0) throw new Error(`shell build: index.html must contain ${what} exactly once`);
  return text.slice(0, at) + replacement + text.slice(at + find.length);
}

// The shell's files as {path: Buffer}, plus the CSP. Pure: reads web/src and assets/vendor, writes nothing.
export async function buildShell({src = SRC, vendorDir = path.join(ROOT, 'assets/vendor')} = {}) {
  const manifest = readManifest(src);
  const shell = manifest.shell;
  if (!shell?.modules || !Array.isArray(shell.styles)) throw new Error('manifest.json: "shell" must name modules and styles');
  const page = assemble({src, modules: null});
  const files = new Map();
  // The address plus a Subresource Integrity attribute: index.html then pins every file by its full SHA-256.
  const add = (name, data) => {
    const bytes = Buffer.from(data);
    files.set(name, bytes);
    return `/${name}" integrity="sha256-${createHash('sha256').update(bytes).digest('base64')}`;
  };

  const css = [page.styles, ...shell.styles.map((file) => fs.readFileSync(path.join(src, file), 'utf8').replace(/\n$/, ''))].join('\n') + '\n';
  const js = await bundleModules({src, entry: shell.modules});
  const legacy = page.legacy + '\n';
  let html = fs.readFileSync(path.join(src, 'index.html'), 'utf8');
  // The local page's static icon points at the board's API; over the relay the shell sets it after
  // connecting, from the encrypted channel (web/src/shell.js).
  html = replaceOnce(html, '  <link rel="icon" type="image/png" href="api/host-icons/claude.png">\n', '', 'the static <link rel="icon">');
  html = replaceOnce(html, `<style>\n${PLACEHOLDERS.styles}\n</style>`, `<link rel="stylesheet" href="${add('assets/' + hashedName('board', '.css', css), css)}">`, 'the <style> placeholder');
  for (const [file, stem] of VENDOR) {
    const data = fs.readFileSync(path.join(vendorDir, file));
    html = replaceOnce(html, `<script src="/assets/vendor/${file}"></script>`, `<script src="${add('assets/vendor/' + hashedName(stem, '.js', data), data)}"></script>`, `the ${file} script`);
  }
  html = replaceOnce(html, `\n${PLACEHOLDERS.modules}\n`, `\n<script src="${add('assets/' + hashedName('shell', '.js', js), js)}"></script>\n`, 'the modules placeholder');
  html = replaceOnce(html, `<script>\n${PLACEHOLDERS.legacy}\n</script>`, `<script src="${add('assets/' + hashedName('board', '.js', legacy), legacy)}"></script>`, 'the legacy placeholder');
  for (const file of VENDOR_LICENSES) files.set('licenses/' + file, fs.readFileSync(path.join(vendorDir, file)));
  files.set('index.html', Buffer.from(html));
  return {files: new Map([...files.entries()].sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))), csp: SHELL_CSP};
}

// Write the shell into `out` (emptied first), with csp.txt, SHA256SUMS and files.json.
export async function writeShell(out) {
  const {files, csp} = await buildShell();
  fs.rmSync(out, {recursive: true, force: true});
  const list = [];
  for (const [name, data] of files) {
    fs.mkdirSync(path.dirname(path.join(out, name)), {recursive: true});
    fs.writeFileSync(path.join(out, name), data);
    list.push({path: name, bytes: data.length, sha256: sha256(data)});
  }
  fs.writeFileSync(path.join(out, 'csp.txt'), csp + '\n');
  fs.writeFileSync(path.join(out, 'SHA256SUMS'), list.map((f) => `${f.sha256}  ${f.path}\n`).join(''));
  fs.writeFileSync(path.join(out, 'files.json'), JSON.stringify({csp, files: list}, null, 2) + '\n');
  return list;
}

async function main(argv) {
  let out = null, shell = false;
  const also = [];
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--out' && i + 1 < argv.length) out = path.resolve(argv[++i]);
    else if (argv[i] === '--also' && i + 1 < argv.length) also.push(path.resolve(argv[++i]));
    else if (argv[i] === '--shell') shell = true;
    else throw new Error(`unknown argument ${argv[i]}; usage: node web/build.mjs [--out FILE] [--also FILE]... | --shell [--out DIR]`);
  }
  if (shell) {
    if (also.length) throw new Error('--also cannot be used with --shell');
    out ??= path.join(ROOT, 'build/shell');
    const list = await writeShell(out);
    const shown = path.relative(ROOT, out);
    console.log(`built the relay shell in ${shown.startsWith('..') ? out : shown} (${list.length} files, ${list.reduce((s, f) => s + f.bytes, 0)} bytes)`);
    return;
  }
  out ??= path.join(ROOT, 'assets/dashboard.html');
  const html = await build();
  for (const target of [out, ...also]) {
    fs.mkdirSync(path.dirname(target), {recursive: true});
    fs.writeFileSync(target, html);
    const shown = path.relative(ROOT, target);
    console.log(`built ${shown.startsWith('..') ? target : shown} (${Buffer.byteLength(html)} bytes)`);
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main(process.argv.slice(2)).catch(error => { console.error(`build: ${error.message}`); process.exitCode = 1; });
}
