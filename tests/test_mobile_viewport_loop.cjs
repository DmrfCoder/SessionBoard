const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const html=fs.readFileSync(process.env.DASHBOARD_HTML||'assets/dashboard.html','utf8');
const resize=html.slice(html.indexOf("  let promptMeasureSignature="),html.indexOf('  // Keyboard geometry'));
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
const pixels=html.slice(html.indexOf('  function updateViewportPixels('),html.indexOf('  function syncMobileViewport('));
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
  vm.runInContext(html.slice(html.indexOf('  function mobileViewportGeometry('),html.indexOf('  function schedulePromptResize(')),scope);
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
  vm.runInContext(html.slice(html.indexOf('  function mobileViewportGeometry('),html.indexOf('  function schedulePromptResize(')),scope);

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
