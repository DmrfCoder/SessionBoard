const assert=require('node:assert/strict'),vm=require('node:vm');
const {legacy,page}=require('./harness/frontend.cjs');
const html=page();
const code=legacy('conversation-scroll.js');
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
  return {c,view,a,b,events,flush,writes:()=>writes,resize:()=>{resize();flush()},
    observe:()=>resize(),pendingFrames:()=>frames.size,userScrollTo:value=>{top=value;events.scroll()}};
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
{
  const {c,view,a,b,resize,flush,userScrollTo}=fixture();
  c.afterRender();flush();resize();
  view.clientHeight-=50;
  view.scrollHeight+=200;
  resize();
  assert.equal(view.scrollTop,1750,'simultaneous resize and growth must keep the latest reply visible');

  userScrollTo(1100);
  const offset=b.getBoundingClientRect().top;
  view.clientHeight+=30;
  view.scrollHeight+=200;
  a.height+=200;
  b.absoluteTop+=200;
  resize();
  assert.equal(view.scrollTop,1300,'simultaneous resize and growth must restore the pre-growth reading anchor');
  assert.equal(b.getBoundingClientRect().top,offset);
}
for(const delta of [-1.5,3]){
  const {c,view,events,flush,observe,resize,userScrollTo}=fixture();
  c.afterRender();flush();resize();
  view.clientHeight-=40;
  view.scrollHeight+=160;
  observe();
  userScrollTo(1500+delta);
  events.scroll();
  assert.ok(view.scrollHeight-view.clientHeight-view.scrollTop>=8);
  flush();
  assert.equal(view.scrollTop,1700,'late scroll events must leave the scheduled bottom scroll intact');

  view.scrollHeight+=200;
  observe();
  userScrollTo(1600);
  flush();
  assert.equal(view.scrollTop,1600,'actual upward scrolling must cancel the scheduled bottom scroll');
  view.scrollHeight+=200;
  resize();
  assert.equal(view.scrollTop,1600,'actual upward scrolling must preserve the reading anchor');
}
{
  const {c,view,flush,resize,userScrollTo}=fixture();
  c.afterRender();flush();resize();
  userScrollTo(1520);
  userScrollTo(1500);
  view.scrollHeight+=200;
  resize();
  assert.equal(view.scrollTop,1700,'returning from iOS rubber-band overscroll must not detach from the bottom');
}
{
  const {c,view,events,flush,observe,resize,writes,pendingFrames,userScrollTo}=fixture();
  c.afterRender();flush();resize();
  events.touchstart();
  const count=writes();
  view.scrollHeight+=200;
  observe();flush();
  assert.equal(writes(),count,'async growth must not scroll under a stationary finger');
  events.touchend();
  assert.equal(pendingFrames(),1,'releasing a stationary finger must reschedule deferred growth');
  flush();
  assert.equal(view.scrollTop,1700,'a stationary tap must keep the latest reply visible after growth');

  view.scrollHeight+=200;
  observe();
  events.touchstart();
  assert.equal(pendingFrames(),0,'touchstart must cancel a pending bottom scroll');
  userScrollTo(1698.5);
  events.touchcancel();
  flush();
  assert.equal(view.scrollTop,1900,'a subpixel write echo must not block resuming after touchcancel');
}
{
  const {c,view,events,flush,resize,writes,userScrollTo}=fixture();
  c.afterRender();flush();resize();
  events.touchstart();
  const count=writes();
  userScrollTo(1496);
  events.touchend();
  assert.equal(writes(),count,'an upward drag must not write on release');
  view.scrollHeight+=200;
  resize();
  assert.equal(view.scrollTop,1496,'an upward drag detaches even when it ends less than 8px from the bottom');
}
for(const mode of ['following','reading','preservingViewport','touching']){
  const {c,view,b,events,flush,resize,writes,pendingFrames,userScrollTo}=fixture();
  c.afterRender();flush();resize();
  if(mode==='reading')userScrollTo(1100);
  if(mode==='touching')events.touchstart();
  if(mode==='preservingViewport'){
    c.beforeRender();c.afterRender({preserveViewport:true});flush();
    b.absoluteTop+=30;
  }
  const top=view.scrollTop,count=writes();
  view.clientHeight-=60;
  c.keepBottomIfNear();
  assert.equal(pendingFrames(),mode==='following'?1:0,mode+' scheduling after app chrome resize');
  if(mode==='following')userScrollTo(top+3);
  flush();
  assert.equal(view.scrollTop,mode==='following'?1560:top,mode+' position after app chrome resize');
  assert.equal(writes(),mode==='following'?count+1:count);
  if(mode==='following'){
    c.keepBottomIfNear();flush();
    assert.equal(writes(),count+1,'an already pinned view must not rewrite scrollTop');
  }
}
{
  const {c,view,events,flush,observe,resize}=fixture();
  c.afterRender();flush();resize();
  events.touchstart();
  view.scrollHeight=2100;
  observe();

  c.reset();
  c.afterRender();flush();
  assert.equal(view.scrollTop,1600,'selection reset must discard the old touch state');
  view.clientHeight=450;
  resize();
  assert.equal(view.scrollTop,1650,'first observation must measure content even if its height matches the old session');
  view.scrollHeight+=200;
  resize();
  assert.equal(view.scrollTop,1850,'later growth in the new session must keep the latest reply visible');
}
{
  // Floating scroll-to-latest button: shows above composer when scrolled away (>96px),
  // displays 有新消息 badge when new content arrives while away, and smoothly jumps to latest without flickering back.
  const frames=new Map();let seq=0,resize;
  const classes=new Set();
  const btnListeners={};
  const labelEl={hidden:true,textContent:''};
  const btnEl={
    hidden:true,title:'',attrs:{},
    classList:{toggle(c,on){if(on)classes.add(c);else classes.delete(c)},contains:c=>classes.has(c)},
    setAttribute(k,v){this.attrs[k]=v},
    addEventListener(name,fn){btnListeners[name]=fn},
  };
  const timers=[];
  const env={
    requestAnimationFrame:fn=>{frames.set(++seq,fn);return seq},
    cancelAnimationFrame:id=>frames.delete(id),
    setTimeout:(fn,ms)=>{timers.push({fn,ms});return timers.length},
    clearTimeout:()=>{},
    document:{getElementById:id=>id==='scroll-bottom-btn'?btnEl:id==='scroll-bottom-label'?labelEl:null},
    ResizeObserver:class{constructor(fn){resize=fn}observe(){}},
  };
  vm.createContext(env);vm.runInContext(code,env);
  const events={};
  let top=0;
  const smoothCalls=[];
  const view={
    scrollHeight:2400,clientHeight:600,clientWidth:400,
    getBoundingClientRect:()=>({top:0}),
    addEventListener:(name,fn)=>events[name]=fn,
    scrollTo(opts){smoothCalls.push(opts);top=opts.top;},
  };
  Object.defineProperty(view,'scrollTop',{get:()=>top,set:v=>{top=Math.max(0,Math.min(v,view.scrollHeight-view.clientHeight))}});
  const a={dataset:{scrollKey:'a'},getBoundingClientRect:()=>({top:0-top,bottom:2400-top})};
  const content={children:[a],addEventListener:()=>{},getBoundingClientRect:()=>({height:view.scrollHeight})};
  const c=env.createConversationScroller(view,content),flush=()=>{for(const [id,fn] of [...frames]){frames.delete(id);fn()}};

  c.afterRender();flush();resize();flush();
  assert.equal(btnEl.hidden,true,'button must stay hidden when at latest message');

  // Scroll up 140px (> 96px threshold) -> button appears as clean circular down arrow (no 有新消息 label yet)
  events.wheel({deltaY:-140});
  view.scrollTop=1660;
  events.scroll();
  assert.equal(btnEl.hidden,false,'button must appear once scrolled up >96px from latest');
  assert.equal(classes.has('has-new'),false);
  assert.equal(labelEl.hidden,true);

  // New reply grows content while scrolled away -> morphs to dark pill with 有新消息
  view.scrollHeight=2700;
  resize();flush();
  assert.equal(btnEl.hidden,false);
  assert.equal(classes.has('has-new'),true);
  assert.equal(labelEl.hidden,false);
  assert.equal(labelEl.textContent,'有新消息');

  // Click floating button -> hides immediately, smoothly scrolls to bottom, ignores mid-flight scroll tick
  smoothCalls.length=0;
  const origScrollTo=view.scrollTo;
  view.scrollTo=opts=>{smoothCalls.push(opts);top=1800;}; // mid-flight position
  btnListeners.click();
  assert.equal(btnEl.hidden,true,'clicking jump button hides it immediately');
  assert.equal(smoothCalls.length,1);
  assert.equal(smoothCalls[0].behavior,'smooth');
  events.scroll(); // mid-flight scroll event while gap > 96
  assert.equal(btnEl.hidden,true,'mid-flight smooth scroll must not flicker button back');

  // Reaching bottom finishes jump cleanly
  top=view.scrollHeight-view.clientHeight;
  events.scroll();
  assert.equal(btnEl.hidden,true);
  view.scrollTo=origScrollTo;
}
assert.ok(html.includes('<div class="composer-area" id="composer-area" hidden><button type="button" class="scroll-bottom-btn" id="scroll-bottom-btn"'),'scroll-bottom button must be anchored directly inside composer-area');
assert.ok(html.includes('.scroll-bottom-btn{position:absolute;left:50%;bottom:calc(100% + 10px);transform:translateX(-50%)'),'scroll-bottom button must sit horizontally centered directly above composer bar');
assert.ok(html.includes("if(selected!==id||generation!==selectionGeneration)return;const merged=mergeMessages("),'old-selection responses must be rejected');
assert.ok(html.includes('function refreshMessages(){if(messagesBusy){messagesAgain=true;return messagesBusy}'),'one conversation request at a time, so replies cannot land out of order');
assert.ok(html.includes('messages.insertBefore(node,cursor)') || html.includes('parent.insertBefore(node,cursor)'), 'unchanged message nodes must be retained');
console.log('Conversation scroll regression checks passed');
