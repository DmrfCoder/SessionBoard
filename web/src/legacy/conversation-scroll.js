// Scroll policy of the conversation pane, plus floating scroll-to-latest button centered above the composer.

// Keep one scroll policy across renders and asynchronous image/layout changes.
function createConversationScroller(view, content){
  let following=true,frame=0,writtenTop=null,anchor=null,touching=false,hasNewWhileAway=false;
  let jumpingToBottom=false,jumpTimer=0;
  let preservingViewport=false,renderAnchor=null;
  let touchStartTop=0,touchStartY=0,touchHasCoords=false,touchMoved=false;
  let touchDraggedUp=false,touchScrolledUp=false,touchPendingApply=false;
  let pointerScrolling=false,userIntentUntil=0;
  let contentHeight=0,viewWidth=0,viewHeight=0;
  const BOTTOM_EPS=8,SHOW_GAP=96,WRITE_EPS=2;
  const clampTop=top=>Math.max(0,Math.min(top,view.scrollHeight-view.clientHeight));
  let lastTop=clampTop(view.scrollTop);
  const gap=()=>view.scrollHeight-view.clientHeight-view.scrollTop;
  const jumpBtn=()=>typeof document!=='undefined'&&typeof document.getElementById==='function'?document.getElementById('scroll-bottom-btn'):null;
  const jumpLabel=()=>typeof document!=='undefined'&&typeof document.getElementById==='function'?document.getElementById('scroll-bottom-label'):null;
  function clearJumpState(){
    jumpingToBottom=false;
    if(jumpTimer&&typeof clearTimeout==='function'){clearTimeout(jumpTimer);jumpTimer=0}
  }
  function syncJumpButton(){
    const btn=jumpBtn();
    if(!btn)return;
    const drafting=typeof draft!=='undefined'&&!!draft&&!(typeof selected!=='undefined'&&selected);
    const farUp=!drafting&&!jumpingToBottom&&!following&&gap()>SHOW_GAP;
    btn.hidden=!farUp;
    const showNew=farUp&&hasNewWhileAway;
    btn.classList?.toggle?.('has-new',showNew);
    btn.setAttribute?.('aria-label',showNew?'有新消息，跳到最新消息':'跳到最新消息');
    btn.title=showNew?'有新消息，点击跳到最新消息':'跳到最新消息';
    const lbl=jumpLabel();
    if(lbl){
      lbl.hidden=!showNew;
      if(showNew)lbl.textContent='有新消息'
    }
  }
  function capture(){
    const top=view.getBoundingClientRect().top;
    const node=[...content.children].find(node=>node.getBoundingClientRect().bottom>top);
    return {key:node?.dataset.scrollKey,viewportKey:node?.dataset.viewportKey,
      offset:node?node.getBoundingClientRect().top-top:0,top:view.scrollTop};
  }
  function write(top){
    const target=clampTop(top);
    // Rewriting an already-clamped bottom on iOS can move the visual viewport
    // and feed another resize/scroll cycle. Leave a stable position untouched.
    if(Math.abs(view.scrollTop-target)>1)view.scrollTop=target;
    writtenTop=view.scrollTop;
    lastTop=clampTop(writtenTop);
  }
  function apply(){
    if(touching)return;
    if(following&&!preservingViewport){write(view.scrollHeight);anchor=null;hasNewWhileAway=false}
    else if(anchor){
      const node=[...content.children].find(node=>preservingViewport&&anchor.viewportKey
        ?node.dataset.viewportKey===anchor.viewportKey:node.dataset.scrollKey===anchor.key);
      if(node)write(view.scrollTop+node.getBoundingClientRect().top-view.getBoundingClientRect().top-anchor.offset);
      else write(anchor.top);
    }
    syncJumpButton();
  }
  function schedule(){
    if(touching){touchPendingApply=true;return}
    cancelAnimationFrame(frame);
    frame=requestAnimationFrame(()=>{frame=0;apply()})
  }
  function stopFollowing(){
    clearJumpState();
    following=false;
    anchor=capture();
    writtenTop=null;
    cancelAnimationFrame(frame);
    frame=0;
    syncJumpButton();
  }
  function jumpToLatestSmooth(){
    clearJumpState();
    preservingViewport=false;
    following=true;
    hasNewWhileAway=false;
    anchor=null;
    jumpingToBottom=true;
    syncJumpButton();
    const target=Math.max(0,view.scrollHeight-view.clientHeight);
    if(typeof view.scrollTo==='function'){
      try{
        view.scrollTo({top:target,behavior:'smooth'});
        if(typeof setTimeout==='function'){
          jumpTimer=setTimeout(()=>{
            jumpTimer=0;
            if(!jumpingToBottom)return;
            jumpingToBottom=false;
            if(following)write(view.scrollHeight);
            syncJumpButton()
          },650)
        }else{
          jumpingToBottom=false;
          write(view.scrollHeight);
          syncJumpButton()
        }
        return
      }catch(e){}
    }
    jumpingToBottom=false;
    write(view.scrollHeight);
    syncJumpButton()
  }
  const initialBtn=jumpBtn();
  if(initialBtn&&typeof initialBtn.addEventListener==='function'){
    initialBtn.addEventListener('click',jumpToLatestSmooth);
  }
  view.addEventListener('scroll',()=>{
    const curTop=clampTop(view.scrollTop),prevTop=clampTop(lastTop);
    lastTop=curTop;
    const hasUserIntent=touching?(!touchHasCoords||touchDraggedUp):pointerScrolling||Date.now()<userIntentUntil;
    // A delayed layout clamp can look like upward scrolling after content grows again.
    if(following&&!preservingViewport&&!hasUserIntent)return;
    if(writtenTop!==null&&Math.abs(view.scrollTop-writtenTop)<=WRITE_EPS){
      if(touching&&!touchHasCoords&&!touchScrolledUp)touchStartTop=curTop;
      return
    }
    writtenTop=null;
    const movedUp=curTop<prevTop-1;
    if(touching&&!touchHasCoords&&(movedUp||curTop<clampTop(touchStartTop)-1))touchScrolledUp=true;
    const dist=gap();
    if(jumpingToBottom){
      if(dist<BOTTOM_EPS){
        clearJumpState();
        following=true;
        hasNewWhileAway=false;
        anchor=null;
        syncJumpButton()
      }
      return
    }
    if(following&&!preservingViewport){
      if(movedUp||touchScrolledUp)stopFollowing();
      return
    }
    following=dist<BOTTOM_EPS&&!touchScrolledUp&&!(hasUserIntent&&movedUp);
    if(following)hasNewWhileAway=false;
    anchor=following&&!preservingViewport?null:capture();
    syncJumpButton();
  },{passive:true});
  function scrollUpFromInput(){
    userIntentUntil=Date.now()+800;
    stopFollowing()
  }
  view.addEventListener('wheel',event=>{if(event.deltaY<0)scrollUpFromInput()},{passive:true});
  view.addEventListener('touchstart',event=>{
    if(touching)return;
    touching=true;
    touchStartTop=lastTop=clampTop(view.scrollTop);
    touchStartY=event?.touches?.[0]?.clientY;
    touchHasCoords=Number.isFinite(touchStartY);
    touchMoved=false;
    touchDraggedUp=false;
    touchScrolledUp=false;
    touchPendingApply=!!frame;
    clearJumpState();
    cancelAnimationFrame(frame);
    frame=0;
  },{passive:true});
  view.addEventListener('touchmove',event=>{
    if(!touching||!touchHasCoords)return;
    const delta=event.touches?.[0]?.clientY-touchStartY;
    if(Math.abs(delta)>4)touchMoved=true;
    if(delta>4){
      touchDraggedUp=touchScrolledUp=true;
      userIntentUntil=Date.now()+1200;
      if(following&&!preservingViewport)stopFollowing()
    }
  },{passive:true});
  const finishTouch=event=>{
    if(!touching||event?.touches?.length)return;
    lastTop=clampTop(view.scrollTop);
    const scrolledUp=touchHasCoords
      ?touchMoved&&touchDraggedUp
      :touchScrolledUp||lastTop<clampTop(touchStartTop)-1;
    const pendingApply=touchPendingApply;
    if(scrolledUp)userIntentUntil=Date.now()+1200;
    clearTouch();
    if(scrolledUp){stopFollowing();return}
    following=following||gap()<BOTTOM_EPS;
    if(following)hasNewWhileAway=false;
    anchor=following&&!preservingViewport?null:capture();
    if(pendingApply&&following&&!preservingViewport)schedule();
    syncJumpButton();
  };
  function clearTouch(){
    touching=false;
    touchStartTop=touchStartY=0;
    touchHasCoords=touchMoved=touchDraggedUp=touchScrolledUp=touchPendingApply=false;
  }
  view.addEventListener('touchend',finishTouch,{passive:true});
  view.addEventListener('touchcancel',finishTouch,{passive:true});
  view.addEventListener('keydown',event=>{
    if(['ArrowUp','PageUp','Home'].includes(event.key)||(event.key===' '&&event.shiftKey))scrollUpFromInput()
  });
  function startPointerScroll(event){
    if(event.target!==view||event.pointerType==='touch')return;
    if(event.button!==1&&!(event.clientX>=view.getBoundingClientRect().left+view.clientWidth-18))return;
    pointerScrolling=true;
    userIntentUntil=Date.now()+1000;
  }
  function finishPointerScroll(){
    if(!pointerScrolling)return;
    pointerScrolling=false;
    userIntentUntil=Date.now()+400;
  }
  view.addEventListener('mousedown',startPointerScroll,{passive:true});
  view.addEventListener('pointerdown',startPointerScroll,{passive:true});
  const pointerReleaseTarget=typeof window!=='undefined'&&typeof window.addEventListener==='function'?window:view;
  for(const type of ['mouseup','pointerup','pointercancel','blur']){
    pointerReleaseTarget.addEventListener(type,finishPointerScroll,{passive:true,capture:true});
  }
  content.addEventListener('load',schedule,true);
  content.addEventListener('error',schedule,true);
  if(typeof ResizeObserver!=='undefined'){
    const observer=new ResizeObserver(()=>{
      const rect=content.getBoundingClientRect(),width=view.clientWidth,height=view.clientHeight;
      const geometryChanged=width!==viewWidth||height!==viewHeight;
      const heightDelta=rect.height-contentHeight;
      const grew=heightDelta>1,shrank=heightDelta<-1;
      contentHeight=rect.height;
      viewWidth=width;
      viewHeight=height;
      lastTop=clampTop(lastTop);
      // Browser chrome, keyboard and composer resize are not new messages.
      // Writing scrollTop here can cause WKWebView to resize its viewport again.
      if(geometryChanged&&!grew&&!shrank){if(!following||preservingViewport)anchor=capture();syncJumpButton();return}
      if(shrank){
        if(following&&!preservingViewport){
          writtenTop=view.scrollTop;
          lastTop=clampTop(writtenTop);
        }else schedule();
        return
      }
      if(grew){if(!following&&!preservingViewport)hasNewWhileAway=true;schedule()}
    });
    observer.observe(view);
    observer.observe(content);
  }
  return {
    reset(){
      clearJumpState();
      cancelAnimationFrame(frame);
      frame=0;
      following=true;
      hasNewWhileAway=false;
      clearTouch();
      pointerScrolling=false;
      userIntentUntil=0;
      preservingViewport=false;
      renderAnchor=null;
      anchor=null;
      writtenTop=null;
      lastTop=0;
      contentHeight=viewWidth=viewHeight=0;
      syncJumpButton();
    },
    beforeRender(){renderAnchor=capture();if(!following)anchor=renderAnchor},
    afterRender({preserveViewport=false}={}){
      preservingViewport=preserveViewport&&!jumpingToBottom;
      if(preservingViewport)anchor=renderAnchor||capture();
      renderAnchor=null;
      apply();schedule()
    },
    latest(){clearJumpState();preservingViewport=false;following=true;hasNewWhileAway=false;anchor=null;apply();schedule()},
    detach(){preservingViewport=false;stopFollowing()},
    keepBottomIfNear(){
      if(!following||preservingViewport)return;
      schedule()
    }
  };
}
