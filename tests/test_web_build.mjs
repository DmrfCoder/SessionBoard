// The committed page (assets/dashboard.html) is exactly what web/build.mjs makes from web/src, the build
// is deterministic, and the page keeps what the board server and the remote gateway rely on.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {test} from 'node:test';
import {fileURLToPath} from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const {build} = await import('../web/build.mjs');
const committed = fs.readFileSync(path.join(ROOT, 'assets/dashboard.html'), 'utf8');

test('assets/dashboard.html is the page built from web/src (run `make build` after changing web/src)', async () => {
  const built = await build();
  assert.ok(built === committed, `assets/dashboard.html is out of date: ${Buffer.byteLength(built)} bytes built, ${Buffer.byteLength(committed)} committed; run make build and commit the result`);
});

test('building twice gives identical bytes', async () => {
  assert.equal(await build(), await build());
});

test('the page keeps what the server and the remote gateway rely on', () => {
  // The gateway inserts its base-path <meta> after the first "<head>" and prefixes every src="/assets/.
  assert.equal(committed.split('<head>').length, 2, 'exactly one <head>');
  assert.deepEqual(committed.match(/src="\/assets\/[^"]*"/g), ['src="/assets/vendor/marked.umd.js"', 'src="/assets/vendor/purify.min.js"']);
  assert.ok(committed.startsWith('<!doctype html>\n') && committed.endsWith('</script></body></html>\n'));
});
