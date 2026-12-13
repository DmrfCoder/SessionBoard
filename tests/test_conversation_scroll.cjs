const assert=require('node:assert/strict'),vm=require('node:vm');
const test=require('node:test');
const {legacy,page}=require('./harness/frontend.cjs');
const html=page();
const code=legacy('conversation-scroll.js');
function fixture(){
  const frames=new Map(),classes=new Set();let seq=0,resize,now=1000,buttonUpdates=0;
  const button={hidden:true,classList:{toggle(name,on){if(on)classes.add(name);else classes.delete(name)}},
    setAttribute(){buttonUpdates++}};
  const env={requestAnimationFrame:fn=>{frames.set(++seq,fn);return seq},cancelAnimationFrame:id=>frames.delete(id),
    Date:{now:()=>now},document:{getElementById:id=>id==='scroll-bottom-btn'?button:null},
    ResizeObserver:class{constructor(fn){resize=fn}observe(){}}};vm.createContext(env);vm.runInContext(code,env);
  const events={},view={scrollHeight:2000,clientHeight:500,clientWidth:390,scrollTop:0,
    getBoundingClientRect:()=>({top:0,left:10}),addEventListener:(name,fn)=>events[name]=fn};
  const a={dataset:{scrollKey:'a'},absoluteTop:0,height:1000},b={dataset:{scrollKey:'b'},absoluteTop:1000,height:1000};
  for(const n of [a,b])n.getBoundingClientRect=()=>({top:n.absoluteTop-view.scrollTop,bottom:n.absoluteTop+n.height-view.scrollTop});
  // Browsers clamp assignments at the scrollable maximum.
  let top=0,writes=0;Object.defineProperty(view,'scrollTop',{get:()=>top,set:value=>{writes++;top=Math.max(0,Math.min(value,view.scrollHeight-view.clientHeight))}});
  const contentEvents={};
  const content={children:[a,b],addEventListener:(name,fn)=>contentEvents[name]=fn,
    getBoundingClientRect:()=>({height:view.scrollHeight})};
  const c=env.createConversationScroller(view,content),flush=()=>{for(const [id,fn] of [...frames]){frames.delete(id);fn()}};
  function block(tagName,absoluteTop,height,children=[]){
    return {tagName,absoluteTop,height,children,getBoundingClientRect(){
      const top=this.absoluteTop-view.scrollTop;
      return {top,bottom:top+this.height,height:this.height}
    }}
  }
  return {c,view,a,b,events,content,contentEvents,block,flush,writes:()=>writes,resize:()=>{resize();flush()},button,
    hasNew:()=>classes.has('has-new'),buttonUpdates:()=>buttonUpdates,advanceTime:ms=>{now+=ms},
    observe:()=>resize(),pendingFrames:()=>frames.size,moveTopTo:value=>{top=value},
    userScrollTo:value=>{top=value;events.scroll()}};
}
const touchAt=clientY=>({touches:[{clientY}]});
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
  const {c,view,a,b,events,resize,flush,userScrollTo}=fixture();
  c.afterRender();flush();resize();
  view.clientHeight-=50;
  view.scrollHeight+=200;
  resize();
  assert.equal(view.scrollTop,1750,'simultaneous resize and growth must keep the latest reply visible');

  events.wheel({deltaY:-200});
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
  events.mousedown({target:view,button:0,clientX:395});
  userScrollTo(1600);
  events.mouseup();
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
  if(mode==='reading'){
    events.wheel({deltaY:-200});
    userScrollTo(1100);
  }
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
for(const source of ['sync-state hidden','details collapsed']){
  const {c,view,events,flush,observe,resize,writes,pendingFrames,moveTopTo,button,hasNew,buttonUpdates}=fixture();
  c.afterRender();flush();resize();
  if(source==='sync-state hidden')view.clientHeight+=40;
  else view.scrollHeight-=240;
  moveTopTo(view.scrollHeight-view.clientHeight);
  c.keepBottomIfNear();

  // The browser delivers the clamp event after delayed media changes the maximum again.
  view.scrollHeight+=420;
  const count=writes(),updates=buttonUpdates();
  events.scroll();
  assert.equal(pendingFrames(),1,source+' must not cancel an already scheduled bottom scroll');
  assert.equal(writes(),count,source+' must not write scrollTop from an input-free scroll event');
  assert.equal(buttonUpdates(),updates,source+' must not update the button from an input-free scroll event');
  observe();flush();
  assert.equal(view.scrollTop,view.scrollHeight-view.clientHeight,source+' must still follow later growth');
  assert.equal(button.hidden,true);
  assert.equal(hasNew(),false);
}
for(const jitter of [0,4,-4]){
  const {c,view,events,flush,observe,resize,writes,moveTopTo,button,hasNew}=fixture();
  c.afterRender();flush();resize();
  events.touchstart(touchAt(100));
  if(jitter)events.touchmove(touchAt(100+jitter));
  const count=writes();
  view.clientHeight+=80;
  moveTopTo(1420);
  view.scrollHeight+=300;
  events.scroll();
  observe();flush();
  assert.equal(writes(),count,'layout must not write scrollTop under a stationary or jittering finger');
  events[jitter<0?'touchcancel':'touchend']({touches:[]});flush();
  assert.equal(view.scrollTop,1720,'a light touch must keep following after browser clamping and growth');
  assert.equal(button.hidden,true);
  assert.equal(hasNew(),false);
}
{
  const {c,view,a,b,events,flush,resize,writes,userScrollTo,advanceTime,button}=fixture();
  c.afterRender();flush();resize();
  events.touchstart(touchAt(100));
  const count=writes();
  events.touchmove(touchAt(106));
  userScrollTo(1496);
  events.touchend({touches:[]});
  advanceTime(200);
  userScrollTo(1494);
  userScrollTo(1100);
  assert.equal(writes(),count,'touch dragging and inertia must never write scrollTop');
  assert.equal(button.hidden,false,'momentum after a short drag must keep the view detached');
  const offset=b.getBoundingClientRect().top;
  a.height+=150;
  b.absoluteTop+=150;
  view.scrollHeight+=150;
  resize();
  assert.equal(view.scrollTop,1250);
  assert.equal(b.getBoundingClientRect().top,offset,'growth must preserve the anchor after inertial scrolling');
}
{
  const {c,view,events,flush,resize,userScrollTo,button,hasNew}=fixture();
  c.afterRender();flush();resize();
  events.keydown({key:' ',shiftKey:true});
  userScrollTo(1200);
  assert.equal(button.hidden,false,'Shift+Space must detach to read older messages');
  view.scrollHeight-=120;
  resize();
  assert.equal(button.hidden,false);
  assert.equal(hasNew(),false,'content shrinking while away must not indicate new messages');
  view.scrollHeight+=200;
  resize();
  assert.equal(hasNew(),false,'layout growth while away is not a message');
  c.afterRender({hasNewMessages:true});
  assert.equal(hasNew(),true,'an explicit message signal must update the button immediately');
}
for(const preserveViewport of [false,true]){
  const {c,view,flush,resize,pendingFrames,userScrollTo,hasNew}=fixture();
  c.afterRender();flush();resize();
  c.beforeRender();c.afterRender({preserveViewport});
  c.detach();
  assert.equal(pendingFrames(),0,'explicit history navigation must cancel the scheduled scroll');
  userScrollTo(1100);
  view.scrollHeight+=200;
  resize();
  assert.equal(view.scrollTop,1100,'history navigation must stay at the chosen message');
  assert.equal(hasNew(),false,'detaching must not turn layout growth into a message');
  c.afterRender({hasNewMessages:true});
  assert.equal(hasNew(),true,'detaching must also clear temporary viewport preservation');
}
{
  const {c,view,events,flush,resize,observe,userScrollTo,advanceTime,button}=fixture();
  c.afterRender();flush();resize();
  events.pointerdown({target:{tagName:'SUMMARY'},button:0,clientX:397,pointerType:'mouse'});
  events.mousedown({target:view,button:0,clientX:200});
  events.pointerdown({target:view,button:0,clientX:397,pointerType:'touch'});
  view.scrollHeight+=200;observe();
  userScrollTo(1350);flush();
  assert.equal(view.scrollTop,1700,'summary clicks, center clicks and touch pointers must not arm the scrollbar');

  events.pointerdown({target:view,button:0,clientX:397,pointerType:'mouse'});
  events.pointercancel();
  advanceTime(399);
  userScrollTo(1400);
  assert.equal(button.hidden,false,'a scrollbar scroll event during the release buffer must detach');
  c.latest();flush();
  events.mousedown({target:view,button:1,clientX:200});
  events.mouseup();
  advanceTime(401);
  view.scrollHeight+=200;observe();
  userScrollTo(1450);flush();
  assert.equal(view.scrollTop,1900,'pointer intent must expire after the release buffer');
}
{
  const {c,view,events,flush,resize,observe,writes,moveTopTo,userScrollTo}=fixture();
  c.afterRender();flush();resize();
  view.clientHeight+=50;
  moveTopTo(1450);
  const count=writes();
  c.keepBottomIfNear();flush();
  assert.equal(writes(),count,'layout already at the new bottom must skip the DOM write');
  view.scrollHeight+=200;observe();
  events.mousedown({target:view,button:1,clientX:200});
  userScrollTo(1448.5);flush();
  assert.equal(view.scrollTop,1650,'a skipped write must refresh the position used to recognize subpixel echoes');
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

  // Layout growth leaves the arrow unchanged. The render signal turns it into a pill.
  view.scrollHeight=2700;
  resize();flush();
  assert.equal(btnEl.hidden,false);
  assert.equal(classes.has('has-new'),false);
  assert.equal(labelEl.hidden,true);
  c.afterRender({hasNewMessages:true});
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
for(const [source,notify] of [['懒图表','observe'],['懒图片','load'],['图片失败占位','error'],['折叠展开','observe']]){
  test(source+'在阅读锚点上方增高时同帧补偿，后续观测不重复补偿',()=>{
    const h=fixture();
    h.c.afterRender();h.flush();h.resize();
    h.events.wheel({deltaY:-200});h.userScrollTo(1100);
    const offset=h.b.getBoundingClientRect().top,count=h.writes();
    h.a.height+=270;h.b.absoluteTop+=270;h.view.scrollHeight+=270;
    if(notify==='observe')h.observe();else h.contentEvents[notify]();
    assert.equal(h.b.getBoundingClientRect().top,offset);
    assert.equal(h.writes(),count+1);
    h.resize();
    assert.equal(h.writes(),count+1);
    assert.equal(h.hasNew(),false);
  });
}

test('拖动和松手保留用户位移，触摸期间同步显示新消息提示',()=>{
  const h=fixture();
  h.c.afterRender();h.flush();h.resize();
  h.events.touchstart(touchAt(100));h.events.touchmove(touchAt(150));
  h.userScrollTo(1350);
  const count=h.writes();
  h.a.height+=220;h.b.absoluteTop+=220;h.view.scrollHeight+=220;
  h.userScrollTo(1300);
  assert.equal(h.view.scrollTop,1520);
  h.observe();
  assert.equal(h.writes(),count+1);
  assert.equal(h.hasNew(),false);
  h.c.beforeRender();h.view.scrollHeight+=120;h.c.afterRender({hasNewMessages:true});
  assert.equal(h.hasNew(),true);
  assert.equal(h.writes(),count+1);
  h.a.height+=160;h.b.absoluteTop+=160;h.view.scrollHeight+=160;
  h.events.touchend({touches:[]});
  assert.equal(h.view.scrollTop,1680,'touchend 必须补偿尚未交付的布局变化');
  h.resize();
  assert.equal(h.writes(),count+2);
});

test('惯性 scroll 早于 ResizeObserver 时保留惯性位移和上方增高',()=>{
  const h=fixture();
  h.c.afterRender();h.flush();h.resize();
  h.events.touchstart(touchAt(100));h.events.touchmove(touchAt(140));
  h.userScrollTo(1330);h.events.touchend({touches:[]});
  const count=h.writes(),offset=h.b.getBoundingClientRect().top;
  h.a.height+=190;h.b.absoluteTop+=190;h.view.scrollHeight+=190;
  h.userScrollTo(1250);
  assert.equal(h.b.getBoundingClientRect().top,offset+80);
  assert.equal(h.view.scrollTop,1440);
  h.observe();
  assert.equal(h.writes(),count+1);
  assert.equal(h.hasNew(),false);
});

test('近底部阅读时，上方收起引发浏览器钳制只补偿剩余位移',()=>{
  const h=fixture();
  h.c.afterRender();h.flush();h.resize();
  h.events.wheel({deltaY:-100});h.userScrollTo(1400);
  const offset=h.b.getBoundingClientRect().top,count=h.writes();
  h.a.height-=300;h.b.absoluteTop-=300;h.view.scrollHeight-=300;
  h.moveTopTo(1200); // 浏览器在 ResizeObserver 通知前已限制到新的最大值
  h.observe();
  assert.equal(h.view.scrollTop,1100);
  assert.equal(h.b.getBoundingClientRect().top,offset);
  assert.equal(h.writes(),count+1);
  assert.equal(h.hasNew(),false);
});

test('非贴底阅读时仅工具栏高度交替变化，视口重排也严格零写入',()=>{
  const h=fixture();
  const rect=h.b.getBoundingClientRect;
  h.b.getBoundingClientRect=()=>{
    const {top,bottom}=rect();
    const shift=h.view.clientHeight===450?20:0;
    return {top:top+shift,bottom};
  };
  h.c.afterRender();h.flush();h.resize();
  h.events.wheel({deltaY:-400});h.userScrollTo(1100);
  const count=h.writes();
  for(let i=0;i<20;i++){
    h.view.clientHeight=i%2?500:450;
    h.resize();
    assert.equal(h.view.scrollTop,1100);
  }
  assert.equal(h.writes(),count);
  assert.equal(h.hasNew(),false);
});

test('长消息内部以首个可见段落锚定，异步增高及渲染前后均可补偿',()=>{
  const h=fixture();
  const intro=h.block('TOWER-VISUAL-HOST',1000,140);
  const paragraph=h.block('P',1140,600);
  const body=h.block('DIV',1000,1000,[intro,paragraph]);
  h.b.children=[body];
  h.c.afterRender();h.flush();h.resize();
  h.events.wheel({deltaY:-300});h.userScrollTo(1200);
  const offset=paragraph.getBoundingClientRect().top;
  intro.height+=240;paragraph.absoluteTop+=240;body.height+=240;h.b.height+=240;h.view.scrollHeight+=240;
  h.observe();
  assert.equal(paragraph.getBoundingClientRect().top,offset);
  intro.height+=50;paragraph.absoluteTop+=50;body.height+=50;h.b.height+=50;h.view.scrollHeight+=50;
  h.c.beforeRender();
  assert.equal(paragraph.getBoundingClientRect().top,offset,'beforeRender 保存快照前补偿待交付的布局变化');
  intro.height+=90;paragraph.absoluteTop+=90;body.height+=90;h.b.height+=90;h.view.scrollHeight+=90;
  h.c.afterRender();
  assert.equal(paragraph.getBoundingClientRect().top,offset);
  assert.equal(h.hasNew(),false);
});

test('折叠隐藏深层锚点时回退顶层坐标，零高度 rect 不会把视口拉回顶部',()=>{
  const h=fixture();
  const paragraph=h.block('P',1130,600);
  const details=h.block('DETAILS',1100,630,[h.block('SUMMARY',1100,30),paragraph]);
  h.b.children=[details];
  h.c.afterRender();h.flush();h.resize();
  h.events.wheel({deltaY:-300});h.userScrollTo(1200);
  const count=h.writes();
  paragraph.getBoundingClientRect=()=>({top:0,bottom:0,height:0});
  details.height=30;h.b.height-=260;h.view.scrollHeight-=260;
  h.observe();
  assert.equal(h.view.scrollTop,1200);
  assert.equal(h.writes(),count);
  h.a.height+=170;h.b.absoluteTop+=170;details.absoluteTop+=170;h.view.scrollHeight+=170;
  h.observe();
  assert.equal(h.view.scrollTop,1370,'之后仍可用顶层锚点补偿');
});

test('替换无键锚点时不会匹配其它无键节点',()=>{
  const h=fixture();
  delete h.a.dataset;delete h.b.dataset;
  h.c.afterRender();h.flush();h.resize();
  h.events.wheel({deltaY:-300});h.userScrollTo(1200);
  const count=h.writes();
  h.c.beforeRender();
  h.content.children[1]=h.block('DIV',1400,1000);
  h.view.scrollHeight+=400;
  h.c.afterRender();
  assert.equal(h.view.scrollTop,1200);
  assert.equal(h.writes(),count);
});

test('贴底静止触摸补偿上方增高，下方增高在松手前零写入',()=>{
  const h=fixture();
  h.c.afterRender();h.flush();h.resize();
  h.events.touchstart(touchAt(100));
  const count=h.writes(),offset=h.b.getBoundingClientRect().top;
  h.a.height+=200;h.b.absoluteTop+=200;h.view.scrollHeight+=200;
  h.observe();
  assert.equal(h.b.getBoundingClientRect().top,offset);
  assert.equal(h.writes(),count+1);
  h.b.height+=300;h.view.scrollHeight+=300;
  h.resize();
  assert.equal(h.view.scrollTop,1700);
  assert.equal(h.writes(),count+1);
  assert.equal(h.hasNew(),false);
  h.events.touchend({touches:[]});h.flush();
  assert.equal(h.view.scrollTop,2000);
});

for(const [boundary,first,second,resting] of [['顶部',-42,-16,0],['底部',1542,1516,1500]]){
  test('iOS '+boundary+'橡皮筋回弹的纯滚动零写入',()=>{
    const h=fixture();
    h.c.afterRender();h.flush();h.resize();
    h.c.detach();h.moveTopTo(first);h.events.touchstart(touchAt(100));
    const count=h.writes();
    h.userScrollTo(second);h.observe();
    assert.equal(h.view.scrollTop,second);
    h.userScrollTo(resting);h.events.touchend({touches:[]});h.resize();
    assert.equal(h.view.scrollTop,resting);
    assert.equal(h.writes(),count);
    assert.equal(h.hasNew(),false);
    h.moveTopTo(second);
    h.c.beforeRender();h.c.afterRender({preserveViewport:true});
    assert.equal(h.view.scrollTop,second,'视口保留重绘也不会截断原始回弹坐标');
    assert.equal(h.writes(),count);
  });
}

assert.ok(html.includes('<div class="composer-area" id="composer-area" hidden><button type="button" class="scroll-bottom-btn" id="scroll-bottom-btn"'),'scroll-bottom button must be anchored directly inside composer-area');
assert.ok(html.includes('.scroll-bottom-btn{position:absolute;left:50%;bottom:calc(100% + 10px);transform:translateX(-50%)'),'scroll-bottom button must sit horizontally centered directly above composer bar');
assert.ok(html.includes("if(selected!==id||generation!==selectionGeneration)return;const merged=mergeMessages("),'old-selection responses must be rejected');
assert.ok(html.includes('function refreshMessages(){if(messagesBusy){messagesAgain=true;return messagesBusy}'),'one conversation request at a time, so replies cannot land out of order');
assert.ok(html.includes('messages.insertBefore(node,cursor)') || html.includes('parent.insertBefore(node,cursor)'), 'unchanged message nodes must be retained');
console.log('Conversation scroll regression checks passed');
