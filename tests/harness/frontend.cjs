// Frontend sources for the tests. Tests load the legacy scripts by file name instead of cutting text out
// of assets/dashboard.html (docs: web/README.md, "测试怎么加载源码"):
//
//   const {legacy, page} = require('./harness/frontend.cjs');
//   vm.runInContext(legacy('api.js', 'outbox.js'), scope);  // web/src/legacy files, in manifest order
//   assert.match(page(), /id="question-panel"/);            // the page as built from web/src
//
// legacy(...files) joins the named files of web/src/legacy in the order of web/src/manifest.json,
// whatever order they are named in, so statements keep the relative order they have in the page. An
// unknown name throws. page() is the page the build writes, without the bundled modules: markup, all
// style sheets and all legacy scripts.
'use strict';
const {assemble, legacySubset} = require('../../web/tools/assemble.cjs');

let built = null;

function legacy(...files) {
  if (!files.length) throw new Error('legacy() needs at least one file name');
  return legacySubset(files);
}

function page() {
  if (built === null) built = assemble().html;
  return built;
}

module.exports = {legacy, page};
