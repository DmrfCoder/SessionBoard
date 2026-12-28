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
// The local page remains unminified and readable in browser developer tools and in diffs. The relay
// shell minifies its assets while preserving the names shared by the legacy scripts. The output
// depends only on the sources and the pinned esbuild version (no timestamps or absolute paths).
import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {createRequire} from 'node:module';
import {createHash} from 'node:crypto';
import {gzipSync} from 'node:zlib';

const require = createRequire(import.meta.url);
const {assemble, readManifest, SRC, PLACEHOLDERS} = require('./tools/assemble.cjs');
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const ASSETS = path.join(ROOT, 'assets');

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
export async function bundleModules({src = SRC, entry = readManifest(src).modules, minify = false} = {}) {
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
    minify,
    sourcemap: false,
    write: false,
    logLevel: 'silent',
  });
  return result.outputFiles[0].text;
}

export async function build({src = SRC} = {}) {
  const manifest = readManifest(src);
  const modules = manifest.modules ? await bundleModules({src, entry: manifest.modules, minify: false}) : null;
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
//   index.html, *-frame.html, assets/*, licenses/*   the files to serve
//   csp.txt                                        the shell's Content-Security-Policy header
//   SHA256SUMS                         `sha256sum -c` format: every served file and its SHA-256
//   files.json                         the same list with sizes, plus the CSP, for publishing hashes
//   *.gz                                          precompressed variants of the canonical files
// Building twice gives identical bytes.

export const SHELL_CSP = [
  "default-src 'none'", "script-src 'self'", "style-src 'self'", "img-src 'self' blob: data:", "media-src 'self' blob:",
  "frame-src 'self' blob:", "connect-src 'self' wss://<relay-host>", "manifest-src 'self'", "object-src 'none'", "base-uri 'none'",
  "form-action 'none'", "frame-ancestors 'none'",
].join('; ');

const VENDOR = [['marked.umd.js', 'marked'], ['purify.min.js', 'purify']];
const VENDOR_LICENSES = ['marked.LICENSE', 'dompurify.LICENSE', 'dompurify.LICENSE-MPL', 'mermaid.LICENSE'];

const sha256 = (data) => createHash('sha256').update(data).digest('hex');
const hashedName = (stem, ext, data) => `${stem}-${sha256(data).slice(0, 16)}${ext}`;
const escapeHtmlAttribute = (value) => value.replaceAll('&', '&amp;').replaceAll('"', '&quot;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');

function replaceOnce(text, find, replacement, what) {
  const at = text.indexOf(find);
  if (at < 0 || text.indexOf(find, at + 1) >= 0) throw new Error(`shell build: index.html must contain ${what} exactly once`);
  return text.slice(0, at) + replacement + text.slice(at + find.length);
}

export async function minifyClassicScript(source) {
  const esbuild = await loadEsbuild();
  const {code} = await esbuild.transform(source, {
    minifyWhitespace: true,
    minifySyntax: true,
    minifyIdentifiers: false,
    legalComments: 'none',
    target: MODULE_TARGET,
    charset: 'utf8',
  });
  return code;
}

// The shell's files as {path: Buffer}, plus the CSP. Pure: reads web/src and assets, writes nothing.
export async function buildShell({src = SRC, vendorDir = path.join(ASSETS, 'vendor'), basePath = ''} = {}) {
  const manifest = readManifest(src);
  const shell = manifest.shell;
  if (!shell?.modules || !Array.isArray(shell.styles)) throw new Error('manifest.json: "shell" must name modules and styles');
  const base = String(basePath || '').replace(/^\/+|\/+$/g, '');
  const cleanBase = base ? `/${base}` : '';
  const page = assemble({src, modules: null});
  const files = new Map();
  const add = (name, data) => {
    const bytes = Buffer.from(data);
    files.set(name, bytes);
    const integrity = createHash('sha256').update(bytes).digest('base64');
    return `${escapeHtmlAttribute(`${cleanBase}/${name}`)}" integrity="sha256-${integrity}`;
  };

  const styles = [page.styles, ...shell.styles.map((file) => fs.readFileSync(path.join(src, file), 'utf8').replace(/\n$/, ''))].join('\n') + '\n';
  const esbuild = await loadEsbuild();
  const [{code: css}, js, legacy] = await Promise.all([
    esbuild.transform(styles, {loader: 'css', minify: true, legalComments: 'none', charset: 'utf8'}),
    bundleModules({src, entry: shell.modules, minify: true}),
    minifyClassicScript(page.legacy + '\n'),
  ]);
  const visualSandbox = fs.readFileSync(path.join(ASSETS, 'visual-sandbox.html'));
  const visualSandboxName = hashedName('visual-sandbox', '.html', visualSandbox);
  files.set('visual-sandbox.html', visualSandbox);
  files.set(visualSandboxName, visualSandbox);
  let html = fs.readFileSync(path.join(src, 'index.html'), 'utf8');
  const baseMeta = cleanBase ? `  <meta name="board-base-path" content="${escapeHtmlAttribute(cleanBase)}">\n` : '';
  const sandboxMeta = `  <meta name="board-visual-sandbox" content="${escapeHtmlAttribute(`${cleanBase}/${visualSandboxName}`)}">\n`;
  const title = '  <title>Tower</title>\n';
  html = replaceOnce(html, title, baseMeta + sandboxMeta + title, 'the <title> tag');
  const mermaid = fs.readFileSync(path.join(vendorDir, 'mermaid.min.js'));
  const mermaidFrameJs = fs.readFileSync(path.join(ASSETS, 'mermaid-frame.js'));
  const mermaidFrameCss = fs.readFileSync(path.join(ASSETS, 'mermaid-frame.css'));
  const mermaidUrl = add(hashedName('assets/vendor/mermaid', '.js', mermaid), mermaid);
  const frameJsUrl = add(hashedName('assets/mermaid-frame', '.js', mermaidFrameJs), mermaidFrameJs);
  const frameCssUrl = add(hashedName('assets/mermaid-frame', '.css', mermaidFrameCss), mermaidFrameCss);
  // The opaque sandbox uses anonymous CORS to verify and use the same response bytes.
  files.set('mermaid-frame.html', Buffer.from(`<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tower Mermaid</title>
<link rel="stylesheet" href="${frameCssUrl}" crossorigin="anonymous">
<script src="${mermaidUrl}" crossorigin="anonymous"></script>
<script src="${frameJsUrl}" crossorigin="anonymous"></script>
</head>
<body></body>
</html>
`));
  // The local page carries static favicon links; strip them in index.html for the strict-CSP relay shell, which
  // mounts its Tower SVG + static /favicon.ico + /apple-touch-icon.png immediately on boot (web/src/shell.js).
  html = replaceOnce(
    html,
    "  <link rel=\"icon\" type=\"image/svg+xml\" href=\"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'%3E%3Cdefs%3E%3ClinearGradient id='bg' x1='0' y1='0' x2='0' y2='1'%3E%3Cstop offset='0%25' stop-color='%231c2945'/%3E%3Cstop offset='100%25' stop-color='%230a1224'/%3E%3C/linearGradient%3E%3CradialGradient id='glow' cx='50%25' cy='38%25' r='52%25'%3E%3Cstop offset='0%25' stop-color='%2329adfa' stop-opacity='.26'/%3E%3Cstop offset='100%25' stop-color='%231a4d99' stop-opacity='0'/%3E%3C/radialGradient%3E%3C/defs%3E%3Crect x='.5' y='.5' width='23' height='23' rx='5.2' fill='url(%23bg)' stroke='%23ffffff' stroke-opacity='.14' stroke-width='.6'/%3E%3Crect x='.5' y='.5' width='23' height='23' rx='5.2' fill='url(%23glow)'/%3E%3Cg transform='translate(2.64 2.64) scale(.78)'%3E%3Cpolygon points='5.5,6.6 18.5,6.6 16.3,11 7.7,11' fill='%2338bdf8' fill-opacity='.38' stroke='%23f8fafc' stroke-width='1.8' stroke-linejoin='round'/%3E%3Cpath d='M10 6.6L10.5 11M14 6.6L13.5 11' stroke='%23f8fafc' stroke-width='1.3' stroke-linecap='round'/%3E%3Cpath d='M4.3 6.6H19.7M12 6.6V3.6M9 11L7.3 20.4M15 11L16.7 20.4M8.3 14.8H15.7M5.2 20.4H18.8' stroke='%23f8fafc' stroke-width='1.8' stroke-linecap='round' stroke-linejoin='round'/%3E%3Ccircle cx='12' cy='2.2' r='1.35' fill='%2356dcff'/%3E%3C/g%3E%3C/svg%3E\">\n"
    + '  <link rel="alternate icon" type="image/x-icon" href="/favicon.ico">\n'
    + '  <link rel="apple-touch-icon" href="/apple-touch-icon.png">\n',
    '',
    'the static <link rel="icon"> group',
  );
  files.set('favicon.ico', fs.readFileSync(path.join(ROOT, 'assets/favicon.ico')));
  files.set('apple-touch-icon.png', fs.readFileSync(path.join(ROOT, 'assets/apple-touch-icon.png')));
  files.set('preview-frame.html', fs.readFileSync(path.join(ROOT, 'web/src/preview-frame.html')));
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

export function gzipShellAsset(data) {
  const compressed = gzipSync(data, {level: 9});
  compressed.writeUInt32LE(0, 4); // MTIME
  compressed[9] = 0x03; // Unix, independent of the build host
  return compressed;
}

// Write the shell into `out` (emptied first), with csp.txt, SHA256SUMS and files.json.
export async function writeShell(out, {basePath = ''} = {}) {
  const {files, csp} = await buildShell({basePath});
  fs.rmSync(out, {recursive: true, force: true});
  const list = [];
  function write(name, bytes) {
    const target = path.join(out, name);
    fs.mkdirSync(path.dirname(target), {recursive: true});
    fs.writeFileSync(target, bytes);
    if (bytes.length >= 1024 && /\.(?:js|css|html|json|txt)$/.test(name)) {
      fs.writeFileSync(target + '.gz', gzipShellAsset(bytes));
    }
  }
  for (const [name, data] of files) {
    write(name, data);
    list.push({path: name, bytes: data.length, sha256: sha256(data)});
  }
  write('csp.txt', Buffer.from(csp + '\n'));
  write('SHA256SUMS', Buffer.from(list.map((f) => `${f.sha256}  ${f.path}\n`).join('')));
  write('files.json', Buffer.from(JSON.stringify({csp, files: list}, null, 2) + '\n'));
  return list;
}

async function main(argv) {
  let out = null, shell = false, basePath = '';
  const also = [];
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--out' && i + 1 < argv.length) out = path.resolve(argv[++i]);
    else if (argv[i] === '--also' && i + 1 < argv.length) also.push(path.resolve(argv[++i]));
    else if (argv[i] === '--base-path' && i + 1 < argv.length) basePath = argv[++i];
    else if (argv[i] === '--shell') shell = true;
    else throw new Error(`unknown argument ${argv[i]}; usage: node web/build.mjs [--out FILE] [--also FILE]... | --shell [--base-path /tower] [--out DIR]`);
  }
  if (shell) {
    if (also.length) throw new Error('--also cannot be used with --shell');
    out ??= path.join(ROOT, 'build/shell');
    const list = await writeShell(out, {basePath});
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
