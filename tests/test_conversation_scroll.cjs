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
