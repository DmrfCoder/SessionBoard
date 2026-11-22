#!/usr/bin/env node
// Build the board page from web/src into one self-contained file (default: assets/dashboard.html).
//
//   node web/build.mjs [--out FILE]
//
// The skeleton web/src/index.html gets the style sheets (web/src/styles) and the legacy scripts
// (web/src/legacy) concatenated in the order of web/src/manifest.json. Nothing is minified: the
// legacy scripts share one classic-script scope and must keep every name, and an unminified page
// stays readable in the browser's developer tools and in diffs. The output depends only on the
// sources (no timestamps, no absolute paths), so building twice gives identical bytes.
import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {createRequire} from 'node:module';

const require = createRequire(import.meta.url);
const {assemble, SRC} = require('./tools/assemble.cjs');
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

export async function build({src = SRC} = {}) {
  return assemble({src}).html;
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
