// A plain-text refusal (gateway 403, dropped tunnel 502) reads as a Chinese reason, not Safari's JSON parse error.
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const html=fs.readFileSync(process.env.DASHBOARD_HTML||'assets/dashboard.html','utf8');
const a=html.indexOf('  async function readJson('),b=html.indexOf('\n',html.indexOf('  function responseProblem('));
assert.ok(a>=0&&b>a,'helpers exist');
const scope={JSON};vm.createContext(scope);vm.runInContext(html.slice(a,b),scope);
const reply=(status,text)=>({status,ok:status>=200&&status<300,text:async()=>text});
(async()=>{
  assert.deepEqual(await scope.readJson(reply(200,'{"ok":true}')),{ok:true});
  assert.equal((await scope.readJson(reply(400,'{"error":"x"}'))).error,'x');
  await assert.rejects(scope.readJson(reply(403,'')),/网关.*403/);
  await assert.rejects(scope.readJson(reply(502,'Mac board is unavailable')),/连不上/);
  await assert.rejects(scope.readJson(reply(413,'')),/413/);
  assert.ok(!/await (response|uploaded)\.json\(\)/.test(html),'every board call goes through readJson');
  console.log('ok');
})().catch(e=>{console.error(e);process.exit(1)});
