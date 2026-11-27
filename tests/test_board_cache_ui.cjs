const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const html=fs.readFileSync(process.env.DASHBOARD_HTML||'assets/dashboard.html','utf8');
const slice=(from,to)=>html.slice(html.indexOf(from),html.indexOf(to));
const env={setTimeout};vm.createContext(env);
vm.runInContext(slice('  function createMessageCache(','  function idbConversationStore('),env);
vm.runInContext(slice('  function resetIn(','  function quotaLines('),env);
(async()=>{
  const saved=new Map(),store={get:async id=>saved.get(id)||null,put:async(id,entry)=>{saved.set(id,entry)}};
  const cache=env.createMessageCache(store,2);
  assert.equal(cache.peek('a'),null);
  cache.save('a',[{text:'1'}],1);cache.save('b',[{text:'2'}],1);cache.save('c',[{text:'3'}],1);
  assert.equal(cache.peek('a'),null,'memory keeps only the most recent sessions');
  assert.equal(cache.peek('c').messages[0].text,'3');
  assert.equal((await cache.load('a')).messages[0].text,'1','an evicted session comes back from browser storage');
  const fresh=env.createMessageCache(store,2);
  assert.equal((await fresh.load('b')).revision,1,'a reloaded page still has the conversation');
  const broken=env.createMessageCache({get:async()=>{throw Error('blocked')},put:()=>{throw Error('blocked')}},2);
  broken.save('x',[],0);assert.equal((await broken.load('y')),null);assert.equal(broken.peek('x').revision,0);
  const now=1000000;
  assert.equal(env.resetIn(now+30,now),'1 分钟后重置');
  assert.equal(env.resetIn(now+45*60,now),'45 分钟后重置');
  assert.equal(env.resetIn(now+3*3600+12*60,now),'3 小时 12 分后重置');
  assert.equal(env.resetIn(now+4*86400+5*3600,now),'4 天 5 小时后重置');
  assert.equal(env.resetIn(now-5,now),'即将重置');
  console.log('board cache ui ok');
})().catch(e=>{console.error(e);process.exit(1)});
{
  const env2={};vm.createContext(env2);
  vm.runInContext(html.slice(html.indexOf('  function activityTime('),html.indexOf('  function promptTime(')+html.slice(html.indexOf('  function promptTime(')).indexOf('\n')+1),env2);
  const running={session_id:'a',status:'running',prompt_at:100,last_activity_at:900};
  const done={session_id:'b',status:'completed',prompt_at:200,last_activity_at:300};
  const order=()=>[running,done].sort((x,y)=>env2.promptTime(y)-env2.promptTime(x)).map(t=>t.session_id).join('');
  assert.equal(order(),'ba','sorted by when the message was sent, not by activity');
  running.last_activity_at=5000;assert.equal(order(),'ba','a busy running session does not jump ahead');
  assert.equal(env2.promptTime({status:'running',turn_started_at:50,created_at:10,last_activity_at:999}),50,'older running sessions use their turn start');
  assert.equal(env2.promptTime({status:'completed',last_activity_at:70}),70);
  console.log('list order ok');
}
