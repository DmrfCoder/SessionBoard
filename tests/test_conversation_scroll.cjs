const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const html=fs.readFileSync(process.env.DASHBOARD_HTML||'assets/dashboard.html','utf8');
const code=html.slice(html.indexOf('  function createConversationScroller('),html.indexOf('  const conversationScroller='));
function fixture(){
  const frames=new Map();let seq=0,resize;
  const env={requestAnimationFrame:fn=>{frames.set(++seq,fn);return seq},cancelAnimationFrame:id=>frames.delete(id),
    ResizeObserver:class{constructor(fn){resize=fn}observe(){}}};vm.createContext(env);vm.runInContext(code,env);
  const events={},view={scrollHeight:2000,clientHeight:500,clientWidth:390,scrollTop:0,
    getBoundingClientRect:()=>({top:0}),addEventListener:(name,fn)=>events[name]=fn};
  const a={dataset:{scrollKey:'a'},absoluteTop:0,height:1000},b={dataset:{scrollKey:'b'},absoluteTop:1000,height:1000};
  for(const n of [a,b])n.getBoundingClientRect=()=>({top:n.absoluteTop-view.scrollTop,bottom:n.absoluteTop+n.height-view.scrollTop});
  // Browsers clamp assignments at the scrollable maximum.
  let top=0,writes=0;Object.defineProperty(view,'scrollTop',{get:()=>top,set:value=>{writes++;top=Math.max(0,Math.min(value,view.scrollHeight-view.clientHeight))}});
  const content={children:[a,b],addEventListener:()=>{},getBoundingClientRect:()=>({height:view.scrollHeight})};
  const c=env.createConversationScroller(view,content),flush=()=>{for(const [id,fn] of [...frames]){frames.delete(id);fn()}};
  return {c,view,a,b,events,flush,writes:()=>writes,resize:()=>{resize();flush()}};
}
{
  const {c,flush,resize,writes}=fixture();c.afterRender();flush();const count=writes();
  for(let i=0;i<50;i++)resize();
  assert.equal(writes(),count,'stable layout notifications must not repeatedly write scrollTop');
}
{
  const {c,view,flush,resize}=fixture();c.reset();c.afterRender();flush();assert.equal(view.scrollTop,1500);
  resize(); // Initial observer delivery establishes measured geometry.
  view.scrollHeight+=600;resize();assert.equal(view.scrollTop,2100,'late image must keep latest visible');
  view.clientHeight=300;resize();assert.equal(view.scrollTop,2100,'viewport-only resize must not force the reading position');
}
{
  const {c,view,flush,resize,writes}=fixture();c.afterRender();flush();resize();const count=writes();
  for(let i=0;i<100;i++){view.clientHeight=i%2?500:430;resize()}
  assert.equal(writes(),count,'alternating mobile toolbar heights must never feed scrollTop writes back into the host');
}
{
  const {c,view,events,flush,resize,writes}=fixture();c.afterRender();flush();resize();
  events.touchstart();const count=writes();view.scrollHeight+=200;resize();
  c.beforeRender();view.scrollHeight+=200;c.afterRender();flush();
  assert.equal(writes(),count,'image loads and polling must not move the conversation under an active finger');
  view.scrollTop=1000;events.scroll();events.touchend();
  c.beforeRender();view.scrollHeight+=100;c.afterRender();flush();
  assert.equal(view.scrollTop,1000,'new replies must preserve manual reading after touch ends');
}
{
  const {c,view,events,b,resize,flush}=fixture();c.afterRender();flush();
  resize();
  events.wheel({deltaY:-500});view.scrollTop=1100;events.scroll();
  c.beforeRender();view.scrollHeight+=500;c.afterRender();flush();assert.equal(view.scrollTop,1100,'append must preserve manual reading');
  b.absoluteTop+=200;view.scrollHeight+=200;resize();assert.equal(view.scrollTop,1300,'late image above anchor must preserve reading position');
  view.scrollTop=view.scrollHeight-view.clientHeight;events.scroll();view.scrollHeight+=300;resize();
  assert.equal(view.scrollTop,view.scrollHeight-view.clientHeight,'returning to bottom resumes following');
}
{
  const {c,view,flush}=fixture();c.afterRender();view.scrollHeight=900;c.reset();c.afterRender();flush();
  assert.equal(view.scrollTop,400,'switching conversations must not retain old scroll position');
}
assert.ok(html.includes("if(selected!==id||generation!==selectionGeneration)return;const merged=mergeMessages("),'old-selection responses must be rejected');
assert.ok(html.includes('function refreshMessages(){if(messagesBusy){messagesAgain=true;return messagesBusy}'),'one conversation request at a time, so replies cannot land out of order');
assert.ok(html.includes('messages.insertBefore(node,cursor)'),'unchanged message nodes must be retained');
console.log('Conversation scroll regression checks passed');
