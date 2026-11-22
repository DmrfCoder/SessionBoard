// The committed page (assets/dashboard.html) is exactly what web/build.mjs makes from web/src, the build
// is deterministic, and the page keeps what the board server and the remote gateway rely on.
// Bundling the modules needs esbuild from node_modules (`make web-deps`); without it only the checks
// that do not bundle run.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {createRequire} from 'node:module';
import {test} from 'node:test';
import {fileURLToPath} from 'node:url';
import {rawTextElements} from '../web/tools/lib/html.mjs';

const require = createRequire(import.meta.url);
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const {build} = await import('../web/build.mjs');
const {assemble} = require('../web/tools/assemble.cjs');
const committed = fs.readFileSync(path.join(ROOT, 'assets/dashboard.html'), 'utf8');

let skip = false;
try { require.resolve('esbuild'); } catch { skip = 'esbuild is not installed (node_modules missing); run `make web-deps` to include this check'; }

test('assets/dashboard.html is the page built from web/src (run `make build` after changing web/src)', {skip}, async () => {
  const built = await build();
  assert.ok(built === committed, `assets/dashboard.html is out of date: ${Buffer.byteLength(built)} bytes built, ${Buffer.byteLength(committed)} committed; run make build and commit the result`);
});

test('building twice gives identical bytes', {skip}, async () => {
  assert.equal(await build(), await build());
});

test('outside the module bundle, assets/dashboard.html matches web/src (checked without esbuild)', () => {
  const bundle = rawTextElements(committed).filter(e => e.kind === 'inline')[0].content;
  assert.ok(assemble({modules: bundle}).html === committed, 'assets/dashboard.html is out of date; run make build and commit the result');
});

test('the page keeps what the server and the remote gateway rely on', () => {
  // The gateway inserts its base-path <meta> after the first "<head>" and prefixes every src="/assets/.
  assert.equal(committed.split('<head>').length, 2, 'exactly one <head>');
  assert.deepEqual(committed.match(/src="\/assets\/[^"]*"/g), ['src="/assets/vendor/marked.umd.js"', 'src="/assets/vendor/purify.min.js"']);
  assert.ok(committed.startsWith('<!doctype html>\n') && committed.endsWith('</script></body></html>\n'));
});
