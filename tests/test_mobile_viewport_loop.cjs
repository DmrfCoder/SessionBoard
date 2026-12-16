const vm=require('node:vm'),assert=require('node:assert/strict');
const {legacy,page}=require('./harness/frontend.cjs');
const resize=legacy('prompt-size.js');
let heightWrites=0;
const input={value:'',clientWidth:350,scrollTop:0,scrollHeight:72,clientHeight:72,style:{}};
Object.defineProperty(input.style,'height',{set:value=>heightWrites++});
const css={minHeight:'72',maxHeight:'320',font:'16px sans-serif',lineHeight:'24',borderTopWidth:'0',borderBottomWidth:'0'};
const env={$:()=>input,getComputedStyle:()=>css};vm.createContext(env);vm.runInContext(resize,env);
env.resizePrompt();assert.equal(heightWrites,2);
for(let i=0;i<100;i++)env.resizePrompt();
assert.equal(heightWrites,2,'viewport scrolling without a change must not shrink/re-expand the composer');
input.value='new input';env.resizePrompt();assert.equal(heightWrites,4);
input.clientWidth=290;env.resizePrompt();assert.equal(heightWrites,6);
css.maxHeight='180';env.resizePrompt();assert.equal(heightWrites,8,'keyboard size changes must still remeasure');
const pixels=legacy('viewport.js');
vm.runInContext(pixels,env);
let pixelWrites=0,value='';const root={style:{getPropertyValue:()=>value,setProperty:(key,v)=>{pixelWrites++;value=v}}};
env.updateViewportPixels(root,'height',600);
for(let i=0;i<100;i++)env.updateViewportPixels(root,'height',600+(i%2));
assert.equal(pixelWrites,1,'one-pixel viewport jitter must not continuously reposition the shell');
env.updateViewportPixels(root,'height',350);assert.equal(pixelWrites,2,'keyboard opening must update viewport height');
console.log('Mobile viewport feedback-loop checks passed');

// Exercise the whole viewport policy rather than only one-pixel rounding.
{
  let focused=false,writes=0;
  const values=new Map(),root={clientHeight:700,style:{
    getPropertyValue:key=>values.get(key)||'',
    setProperty:(key,value)=>{writes++;values.set(key,value)},
    removeProperty:key=>values.delete(key)
  }};
  const viewport={height:700,scale:1,offsetTop:0};
  const scope={Number,Math,innerHeight:700,document:{documentElement:root,
    activeElement:{matches:()=>focused}},window:{visualViewport:viewport},
    $:()=>({classList:{toggle:()=>{},remove:()=>{}}}),
    matchMedia:()=>({matches:true}),resizePrompt:()=>{}};
  vm.createContext(scope);
  vm.runInContext(legacy('viewport-state.js','viewport.js'),scope);
  for(let i=0;i<100;i++){viewport.height=i%2?700:650;viewport.offsetTop=i%2?40:0;scope.syncMobileViewport()}
  assert.equal(writes,0,'reading mode must leave viewport sizing to CSS even for large host changes');
  focused=true;viewport.height=380;scope.syncMobileViewport();
  assert.equal(values.get('--board-viewport-height'),'380px','keyboard must keep composer visible');
  focused=false;scope.syncMobileViewport();assert.equal(values.size,0,'blur must restore CSS geometry');
}
console.log('Reading and keyboard viewport policy checks passed');

// Zoom while keyboard cutout is active (e.g. WebKit auto-zoom on input focus) must never trap .shell on blur.
{
  let focused=false,writes=0,resizes=0;
  const values=new Map(),classes=new Set();
  const root={clientHeight:700,style:{
    getPropertyValue:key=>values.get(key)||'',
    setProperty:(key,value)=>{writes++;values.set(key,value)},
    removeProperty:key=>{values.delete(key)}
  }};
  const shell={classList:{
    add:c=>classes.add(c),
    remove:c=>classes.delete(c),
    toggle:(c,on)=>{if(on===undefined?!classes.has(c):on)classes.add(c);else classes.delete(c)},
    contains:c=>classes.has(c),
  }};
  const viewport={height:700,scale:1,offsetTop:0};
  const scope={Number,Math,innerHeight:700,document:{documentElement:root,
    activeElement:{matches:()=>focused}},window:{visualViewport:viewport},
    $:()=>shell,matchMedia:()=>({matches:true}),resizePrompt:()=>{resizes++}};
  vm.createContext(scope);
  vm.runInContext(legacy('viewport-state.js','viewport.js'),scope);

  // 1) Keyboard opens at scale 1 with offsetTop 130 -> sets cutout variables and keyboard-open
  focused=true;viewport.height=380;viewport.offsetTop=130;viewport.scale=1;
  scope.syncMobileViewport();
  assert.equal(values.get('--board-viewport-height'),'380px');
  assert.equal(values.get('--board-viewport-top'),'130px');
  assert.equal(classes.has('keyboard-open'),true);

  // 2) WebKit auto-zooms to scale 1.23 and user dismisses keyboard (blur while zoomed)
  viewport.scale=1.23;
  focused=false;
  scope.syncMobileViewport();
  assert.equal(values.has('--board-viewport-height'),false,'blur while zoomed must clear --board-viewport-height');
  assert.equal(values.has('--board-viewport-top'),false,'blur while zoomed must clear --board-viewport-top');
  assert.equal(classes.has('keyboard-open'),false,'blur while zoomed must clear keyboard-open');
  assert.ok(resizes>=2,'syncMobileViewport must remeasure prompt after clearing zoomed cutout');
}
console.log('Zoomed keyboard cutout cleanup checks passed');

// Mobile CSS zoom-prevention checks: viewport maximum-scale=1, touch-action:manipulation, and 16px controls.
{
  const html=page();
  const metaMatch=html.match(/<meta\s+name="viewport"\s+content="([^"]+)"/i);
  assert.ok(metaMatch,'viewport meta tag must exist');
  assert.match(metaMatch[1],/\bmaximum-scale=1\b/,'viewport meta must include maximum-scale=1');
  const styleBlock=html.slice(html.indexOf('<style>'),html.indexOf('</style>'));
  assert.match(styleBlock,/:root\{[^}]*touch-action\s*:\s*manipulation/,':root must set touch-action:manipulation');

  const mobile16Match=styleBlock.match(/@media\(max-width:760px\)\{([^{}]*\{[^}]*font-size\s*:\s*16px[^}]*\}[^{}]*)\}/g)||[];
  const mobile16Css=mobile16Match.join('\n');
  for(const selector of ['.question-panel textarea','.modal textarea','.folder-new input','.composer-options select','.draft-options select']){
    assert.ok(mobile16Css.includes(selector),`mobile 16px rule must cover ${selector}`);
  }
  const lastMobile16Idx=styleBlock.lastIndexOf('.folder-new input');
  const desktopFolderNewIdx=styleBlock.indexOf('.folder-new input{');
  assert.ok(desktopFolderNewIdx>=0&&lastMobile16Idx>desktopFolderNewIdx,'mobile 16px rule must appear after desktop .folder-new input rule');
}
console.log('Mobile CSS zoom-prevention checks passed');

// Offscreen mirror measurement must never collapse a multi-line prompt to height:auto
// (which would expand the flex conversation pane and clamp its scrollTop upward on every keystroke).
{
  const appended=[];
  let mirrorEl=null;
  const doc={
    body:{
      appendChild(el){
        el.isConnected=true;
        el.ownerDocument=doc;
        appended.push(el);
        return el;
      }
    },
    createElement(tag){
      assert.equal(tag,'textarea');
      const el={
        tagName:'TEXTAREA',
        value:'',
        style:{},
        dataset:{},
        attrs:{},
        isConnected:false,
        ownerDocument:doc,
        setAttribute(k,v){this.attrs[k]=v},
        get scrollHeight(){
          const lines=String(this.value||'').split('\n').length;
          return 17+lines*22;
        }
      };
      mirrorEl=el;
      return el;
    }
  };
  let currentHeight='171px';
  let conversationScrollTop=1500;
  const conversationScrollHeight=2000;
  const baseConversationHeight=500;
  const heightWrites=[];
  let keepBottomCalls=0;
  const input={
    value:'l1\nl2\nl3\nl4\nl5\nl6\nl7',
    clientWidth:760,
    offsetWidth:760,
    scrollTop:0,
    scrollHeight:171,
    clientHeight:171,
    ownerDocument:doc,
    style:{}
  };
  Object.defineProperty(input.style,'height',{
    get(){return currentHeight},
    set(val){
      heightWrites.push(val);
      currentHeight=val;
      // Simulate browser flex-column clamping when prompt collapses to auto/minHeight.
      const numeric=val==='auto'?44:(parseFloat(val)||44);
      const convHeight=baseConversationHeight+(171-numeric);
      const maxScroll=Math.max(0,conversationScrollHeight-convHeight);
      if(conversationScrollTop>maxScroll)conversationScrollTop=maxScroll;
    }
  });
  const css={
    minHeight:'44px',maxHeight:'220px',font:'14.25px sans-serif',fontFamily:'sans-serif',
    fontSize:'14.25px',lineHeight:'21.66px',paddingTop:'11px',paddingRight:'14px',
    paddingBottom:'6px',paddingLeft:'14px',borderTopWidth:'0px',borderBottomWidth:'0px',
    borderLeftWidth:'0px',borderRightWidth:'0px',whiteSpace:'pre-wrap'
  };
  const env={
    document:doc,
    $:id=>id==='prompt'?input:null,
    getComputedStyle:()=>css,
    conversationScroller:{keepBottomIfNear(){keepBottomCalls++}},
    JSON,Math,Number,parseFloat
  };
  vm.createContext(env);
  vm.runInContext(resize,env);

  // Typing characters on the same line (including IME composition) must not touch height or clamp scrollTop.
  for(const text of [
    "l1\nl2\nl3\nl4\nl5\nl6\nl7d",
    "l1\nl2\nl3\nl4\nl5\nl6\nl7d'd",
    "l1\nl2\nl3\nl4\nl5\nl6\nl7d'd'd'd'd",
    "l1\nl2\nl3\nl4\nl5\nl6\nl7大大大大大"
  ]){
    input.value=text;
    env.resizePrompt();
  }
  assert.equal(appended.length,1,'must reuse a single offscreen mirror textarea');
  assert.equal(mirrorEl.attrs['aria-hidden'],'true');
  assert.equal(mirrorEl.style.position,'fixed');
  assert.deepEqual(heightWrites,[],'same-line typing must not write input.style.height at all');
  assert.equal(conversationScrollTop,1500,'conversation scrollTop must never be clamped while typing');
  assert.equal(keepBottomCalls,0,'unchanged prompt height must not schedule bottom scroll');

  // Wrapping/adding a new line writes height once directly (never auto) and keeps bottom pinned.
  input.value+='\nl8';
  env.resizePrompt();
  assert.deepEqual(heightWrites,['193px'],'adding a line must write the new pixel height once without auto');
  assert.equal(conversationScrollTop,1500,'growing prompt must not clamp scrollTop upward');
  assert.equal(keepBottomCalls,1,'growing prompt height must notify conversationScroller.keepBottomIfNear');

  // Deleting one line shrinks smoothly by one line (never collapsing through auto to 44px).
  input.value='l1\nl2\nl3\nl4\nl5\nl6\nl7';
  env.resizePrompt();
  assert.deepEqual(heightWrites,['193px','171px'],'shrinking one line must write directly without collapsing to auto');
  assert.equal(conversationScrollTop,1500);

  // Hidden prompt (width 0) must not measure or poison the signature cache.
  input.clientWidth=0;
  input.offsetWidth=0;
  input.value='short';
  env.resizePrompt();
  assert.deepEqual(heightWrites,['193px','171px'],'zero-width hidden prompt must skip resizing');
  input.clientWidth=760;
  input.offsetWidth=760;
  env.resizePrompt();
  assert.deepEqual(heightWrites,['193px','171px','44px'],'once visible again, prompt must resize accurately');
}
console.log('Offscreen mirror prompt-resize anti-flicker checks passed');
