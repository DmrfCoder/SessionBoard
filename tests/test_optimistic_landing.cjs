// A sent message's placeholder disappears once the board shows it, even if the list shrank meanwhile.
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const html=fs.readFileSync(process.env.DASHBOARD_HTML||'assets/dashboard.html','utf8');
const a=html.indexOf('  function landedCount('),b=html.indexOf('\n',a);
assert.ok(a>=0,'landedCount exists');
const scope={serverMessages:[]};vm.createContext(scope);vm.runInContext(html.slice(a,b),scope);
const user=text=>({role:'user',text}),reply={role:'assistant',text:'好'};
// At send time: 3 items, the last a next-step box that will merge into the final answer.
scope.serverMessages=[user('之前的问题'),reply,{role:'assistant',text:''}];
const item={text:'用方案B'};item.baselineMatches=scope.landedCount(item);item.baselineCount=scope.serverMessages.length;
// The box merged (list shrank by one), then the sent message arrived at index 2 < baselineCount.
scope.serverMessages=[user('之前的问题'),reply,user('用方案B')];
assert.equal(scope.serverMessages.slice(item.baselineCount).length,0,'position-based matching would miss it');
assert.ok(scope.landedCount(item)>item.baselineMatches,'count-based matching sees it landed');
// Sending the same text again waits for a second copy, not the earlier one.
const again={text:'用方案B'};again.baselineMatches=scope.landedCount(again);
assert.ok(!(scope.landedCount(again)>again.baselineMatches));
scope.serverMessages.push(reply,user('用方案B'));
assert.ok(scope.landedCount(again)>again.baselineMatches);
assert.ok(html.includes('item.baselineMatches!==undefined&&landedCount(item)>item.baselineMatches'),'refresh uses the count');
assert.ok(html.includes('message.request_id===item.requestId'),'a Claude message carrying this send\'s request id settles it exactly');
console.log('ok');
