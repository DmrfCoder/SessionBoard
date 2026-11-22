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
//
// The legacy scripts reach the board through the bridge (Tatai.net, web/src/net), which the module
// bundle sets up in the page. The bundle does not run in a test's vm context, so legacy() starts with
// NET_DOUBLE: when the context has no Tatai of its own, it routes Tatai.net back to the names tests
// stub -- fetch, EventSource and boardPath -- which are the names the legacy code called itself before
// the transport existed. Tests keep their stubs and assertions; the real transport is tested in
// tests/test_net.mjs.
'use strict';
const {assemble, legacySubset} = require('../../web/tools/assemble.cjs');

const NET_DOUBLE = `if(typeof Tatai==='undefined')globalThis.Tatai={net:{
  request:(path,init)=>fetch(path,init),
  upload:(path,body,type)=>fetch(path,{method:'POST',headers:{'Content-Type':type},body}),
  canStream:()=>typeof EventSource==='function',
  events:path=>new EventSource(boardPath(path)),
  image:(path,apply)=>{const url=typeof boardPath==='function'?boardPath(path):path;apply(url);return Promise.resolve(url)},
}};
if(typeof uiText!=='function')globalThis.uiText=(key,fallback,vars)=>{
  if(typeof Tatai!=='undefined'&&Tatai.i18n&&typeof Tatai.i18n.t==='function')return Tatai.i18n.t(key,vars,fallback);
  let text=typeof fallback==='string'?fallback:key;
  if(vars&&typeof vars==='object')text=text.replace(/\\{(\\w+)\\}/g,(_,k)=>(vars[k]!==undefined&&vars[k]!==null?String(vars[k]):''));
  return text;
};
`;

let built = null;

function legacy(...files) {
  if (!files.length) throw new Error('legacy() needs at least one file name');
  return NET_DOUBLE + legacySubset(files);
}

function page() {
  if (built === null) built = assemble().html;
  return built;
}

module.exports = {legacy, page, NET_DOUBLE};
