// Scroll policy of the conversation pane, plus floating scroll-to-latest button centered above the composer.

// Keep one scroll policy across renders and asynchronous image/layout changes.
function createConversationScroller(view, content){
  let following=true,frame=0,writtenTop=null,anchor=null,touching=false,hasNewWhileAway=false;
  let jumpingToBottom=false,jumpTimer=0;
  let preservingViewport=false,renderAnchor=null;
  let touchStartedFollowing=false,touchStartTop=0,touchScrolledUp=false,touchPendingApply=false;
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
    if(Math.abs(view.scrollTop-target)>1){
      view.scrollTop=target;
      writtenTop=view.scrollTop;
    }
    lastTop=clampTop(view.scrollTop);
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
    if(writtenTop!==null&&Math.abs(view.scrollTop-writtenTop)<=WRITE_EPS){
      if(touching&&!touchScrolledUp)touchStartTop=curTop;
      return
    }
    writtenTop=null;
    const movedUp=curTop<prevTop-1;
    if(touching&&(movedUp||curTop<clampTop(touchStartTop)-1))touchScrolledUp=true;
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
    // A delayed scroll event can arrive after layout opens a gap below us.
    if(following&&!preservingViewport){
      if(movedUp||touchScrolledUp)stopFollowing();
      return
    }
    following=dist<BOTTOM_EPS&&!touchScrolledUp;
    if(following)hasNewWhileAway=false;
    anchor=following&&!preservingViewport?null:capture();
    syncJumpButton();
  },{passive:true});
  view.addEventListener('wheel',event=>{if(event.deltaY<0)stopFollowing()},{passive:true});
  view.addEventListener('touchstart',()=>{
    if(touching)return;
    touching=true;
    touchStartedFollowing=following;
    touchStartTop=lastTop=clampTop(view.scrollTop);
    touchScrolledUp=false;
    touchPendingApply=!!frame;
    clearJumpState();
    cancelAnimationFrame(frame);
    frame=0;
  },{passive:true});
  const finishTouch=event=>{
    if(!touching||event?.touches?.length)return;
    touching=false;
    lastTop=clampTop(view.scrollTop);
    const scrolledUp=touchScrolledUp||lastTop<clampTop(touchStartTop)-1;
    const pendingApply=touchPendingApply;
    touchScrolledUp=false;
    touchPendingApply=false;
    if(scrolledUp){stopFollowing();return}
    following=touchStartedFollowing||gap()<BOTTOM_EPS;
    if(following)hasNewWhileAway=false;
    anchor=following&&!preservingViewport?null:capture();
    if(pendingApply&&following&&!preservingViewport)schedule();
    syncJumpButton();
  };
  view.addEventListener('touchend',finishTouch,{passive:true});
  view.addEventListener('touchcancel',finishTouch,{passive:true});
  view.addEventListener('keydown',event=>{
    if(['ArrowUp','PageUp','Home'].includes(event.key))stopFollowing()
  });
  content.addEventListener('load',schedule,true);
  content.addEventListener('error',schedule,true);
  if(typeof ResizeObserver!=='undefined'){
    const observer=new ResizeObserver(()=>{
      const rect=content.getBoundingClientRect(),width=view.clientWidth,height=view.clientHeight;
      const geometryChanged=width!==viewWidth||height!==viewHeight;
      const grew=Math.abs(rect.height-contentHeight)>1;
      contentHeight=rect.height;
      viewWidth=width;
      viewHeight=height;
      lastTop=clampTop(lastTop);
      // Browser chrome, keyboard and composer resize are not new messages.
      // Writing scrollTop here can cause WKWebView to resize its viewport again.
      if(geometryChanged&&!grew){if(!following||preservingViewport)anchor=capture();syncJumpButton();return}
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
      touching=false;
      touchStartedFollowing=false;
      touchStartTop=0;
      touchScrolledUp=false;
      touchPendingApply=false;
      preservingViewport=false;
      renderAnchor=null;
      anchor=null;
      writtenTop=null;
      lastTop=clampTop(view.scrollTop);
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
    keepBottomIfNear(){
      if(!following||preservingViewport||touching)return;
      cancelAnimationFrame(frame);
      frame=requestAnimationFrame(()=>{frame=0;if(following&&!preservingViewport&&!touching)apply()})
    }
  };
}
