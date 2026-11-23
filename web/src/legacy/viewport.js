// Mobile viewport and on-screen keyboard geometry.

// Keyboard geometry is independent of 100dvh on iOS/WKWebView.
function mobileViewportGeometry(viewHeight,layoutHeight,baselineHeight,focused,scale,offsetTop){
  if(Math.abs(scale-1)>.05||!Number.isFinite(viewHeight)||viewHeight<=0)return null;
  return {height:Math.round(viewHeight),top:Math.max(0,offsetTop||0),keyboard:focused&&Math.max(layoutHeight,baselineHeight)-viewHeight>100};
}

function textEntryFocused(){
  return !!document.activeElement?.matches('textarea,input:not([type=checkbox]):not([type=radio]):not([type=button]):not([type=file])')
}

function updateViewportPixels(root,name,value){
  const current=parseFloat(root.style.getPropertyValue(name));
  if(!Number.isFinite(current)||Math.abs(current-value)>1)root.style.setProperty(name,Math.round(value)+'px');
}

function syncMobileViewport(){
  const root=document.documentElement,shell=$('shell'),viewport=window.visualViewport;
  const wasKeyboard=typeof shell.classList?.contains==='function'?shell.classList.contains('keyboard-open'):false;
  const clearOverride=()=>{
    if(root.style.getPropertyValue('--board-viewport-height'))root.style.removeProperty('--board-viewport-height');
    if(root.style.getPropertyValue('--board-viewport-top'))root.style.removeProperty('--board-viewport-top');
    shell.classList.remove('keyboard-open');
  };
  if(!matchMedia('(max-width:760px)').matches){
    clearOverride();
    mobileBaselineHeight=0;
    resizePrompt();
    return
  }
  const focused=textEntryFocused();
  const layoutHeight=Math.max(innerHeight,root.clientHeight),viewHeight=viewport?.height||innerHeight;
  if(!focused)mobileBaselineHeight=layoutHeight;
  else mobileBaselineHeight=Math.max(mobileBaselineHeight,layoutHeight);
  const geometry=mobileViewportGeometry(viewHeight,layoutHeight,mobileBaselineHeight,focused,viewport?.scale||1,viewport?.offsetTop||0);
  if(!geometry){
    clearOverride();
    resizePrompt();
    return
  }
  // Let the fixed CSS container follow host bounds while reading. Only the
  // on-screen keyboard requires a visual-viewport override in WKWebView.
  if(geometry.keyboard){
    updateViewportPixels(root,'--board-viewport-height',geometry.height);
    updateViewportPixels(root,'--board-viewport-top',geometry.top);
    shell.classList.toggle('keyboard-open',true);
    if(typeof closeSettings==='function')closeSettings();
    if(!wasKeyboard&&typeof conversationScroller!=='undefined')conversationScroller?.keepBottomIfNear?.()
  }else{
    clearOverride();
  }
  resizePrompt();
}

function schedulePromptResize(){
  cancelAnimationFrame(promptResizeFrame);
  promptResizeFrame=requestAnimationFrame(syncMobileViewport)
}
