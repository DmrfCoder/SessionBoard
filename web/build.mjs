#!/usr/bin/env node
// Build the board page from web/src into one self-contained file (default: assets/dashboard.html).
//
//   node web/build.mjs [--out FILE]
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

const require = createRequire(import.meta.url);
const {assemble, readManifest, SRC} = require('./tools/assemble.cjs');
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

// The modules under web/src as one IIFE.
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

async function main(argv) {
  let out = path.join(ROOT, 'assets/dashboard.html');
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--out' && i + 1 < argv.length) out = path.resolve(argv[++i]);
    else throw new Error(`unknown argument ${argv[i]}; usage: node web/build.mjs [--out FILE]`);
  }
  const html = await build();
  fs.mkdirSync(path.dirname(out), {recursive: true});
  fs.writeFileSync(out, html);
  const shown = path.relative(ROOT, out);
  console.log(`built ${shown.startsWith('..') ? out : shown} (${Buffer.byteLength(html)} bytes)`);
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main(process.argv.slice(2)).catch(error => { console.error(`build: ${error.message}`); process.exitCode = 1; });
}
