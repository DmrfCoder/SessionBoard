// Scroll policy of the conversation pane, plus floating scroll-to-latest button centered above the composer.

// .conversation uses overflow-anchor: none so JS anchors once in Chromium and
// follows the same policy in Safari and iOS WKWebView.
function createConversationScroller(view, content){
  let following=true,frame=0,writtenTop=null,anchor=null,touching=false,hasNewWhileAway=false;
  let jumpingToBottom=false,jumpTimer=0;
  let preservingViewport=false,renderAnchor=null;
  let touchStartTop=0,touchStartY=0,touchHasCoords=false,touchMoved=false;
  let touchDraggedUp=false,touchScrolledUp=false,touchPendingApply=false;
  let pointerScrolling=false,userIntentUntil=0;
  let contentHeight=0,viewWidth=0,viewHeight=0;
  const BOTTOM_EPS=8,SHOW_GAP=96,WRITE_EPS=2;
  const anchorLeaves=new Set(['P','H1','H2','H3','H4','H5','H6','PRE','TABLE','THEAD','TFOOT','TR','TD','TH',
    'SUMMARY','IMG','IFRAME','SVG','VIDEO','AUDIO','CANVAS','BUTTON','A','CODE','SPAN','TOWER-VISUAL-HOST']);
  const clampTop=top=>Math.max(0,Math.min(top,view.scrollHeight-view.clientHeight));
  const rectHeight=rect=>rect.height??rect.bottom-rect.top;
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
  function firstVisible(children,viewTop,viewBottom=Infinity){
    for(const node of children||[]){
      if(node.hidden||node.dataset?.scrollAnchor==='ignore')continue;
      const rect=node.getBoundingClientRect();
      if(rectHeight(rect)>0&&rect.bottom>viewTop&&rect.top<viewBottom)return {node,rect};
    }
    return null
  }
  function findDeepAnchor(block,viewTop){
    for(let depth=0;depth<8&&block.rect.top<viewTop-1;depth++){
      if(anchorLeaves.has(block.node.tagName?.toUpperCase()))break;
      const child=firstVisible(block.node.children,viewTop,viewTop+view.clientHeight);
      if(!child)break;
      block=child;
    }
    return block
  }
  function capture(){
    const rawTop=view.scrollTop,viewTop=view.getBoundingClientRect().top;
    const viewBottom=viewTop+view.clientHeight;
    const first=firstVisible(content.children,viewTop,viewBottom);
    const top=clampTop(rawTop);
    if(!first)return {top};
    const {node,rect}=first,deep=findDeepAnchor(first,viewTop);
    const offset=deep.rect.top-viewTop,nodeOffset=rect.top-viewTop;
    const fallbacks=[];
    let passedFirst=false;
    for(const candidate of content.children||[]){
      if(candidate===node){passedFirst=true;continue}
      if(!passedFirst||candidate.hidden||candidate.dataset?.scrollAnchor==='ignore')continue;
      const candidateRect=candidate.getBoundingClientRect();
      if(rectHeight(candidateRect)<=0||candidateRect.bottom<=viewTop||candidateRect.top>=viewBottom)continue;
      const nodeOffset=candidateRect.top-viewTop;
      fallbacks.push({node:candidate,nodeOffset,nodeDocTop:rawTop+nodeOffset,
        key:candidate.dataset?.scrollKey??null,viewportKey:candidate.dataset?.viewportKey??null});
      if(fallbacks.length===3)break;
    }
    // Raw scrollTop cancels the rect's movement even during iOS rubber-banding.
    return {node,el:deep.node,offset,docTop:rawTop+offset,nodeOffset,nodeDocTop:rawTop+nodeOffset,top,
      key:node.dataset?.scrollKey??null,viewportKey:node.dataset?.viewportKey??null,fallbacks};
  }
  function resolveAnchor(saved){
    const el=saved.el;
    const containsTopNode=()=>Array.prototype.includes.call(content.children,saved.node);
    const alive=el&&el.isConnected!==false&&(el.isConnected!==undefined||containsTopNode())&&
      (typeof content.contains==='function'?content.contains(el):containsTopNode());
    const deepRect=alive&&!el.hidden&&el.getBoundingClientRect();
    const deepVisible=deepRect&&rectHeight(deepRect)>0;
    const byViewport=preservingViewport&&saved.viewportKey!=null;
    const node=byViewport?Array.prototype.find.call(content.children,node=>node.dataset?.viewportKey===saved.viewportKey):null;
    if(deepVisible&&(!byViewport||node===el||node?.contains?.(el)||node===saved.node)){
      return {rect:deepRect,offset:saved.offset,docTop:saved.docTop};
    }
    const fallback=node||(saved.key!=null&&Array.prototype.find.call(content.children,node=>node.dataset?.scrollKey===saved.key));
    const rect=fallback&&!fallback.hidden&&fallback.getBoundingClientRect();
    if(rect&&rectHeight(rect)>0)return {rect,offset:saved.nodeOffset,docTop:saved.nodeDocTop};
    // Pagination may merge away the first process block. Preserve another
    // original content node rather than anchoring to the fixed history control.
    for(const fb of saved.fallbacks||[]){
      const node=fb.node;
      if(node.hidden||node.dataset?.scrollAnchor==='ignore'||node.isConnected===false||
        !Array.prototype.includes.call(content.children,node))continue;
      const rect=node.getBoundingClientRect();
      if(rectHeight(rect)>0)return {rect,offset:fb.nodeOffset,docTop:fb.nodeDocTop};
    }
  }
  function write(top){
    const target=clampTop(top);
    // Rewriting an already-clamped bottom on iOS can move the visual viewport
    // and feed another resize/scroll cycle. Leave a stable position untouched.
    const moved=Math.abs(view.scrollTop-target)>1;
    if(moved)view.scrollTop=target;
    writtenTop=view.scrollTop;
    lastTop=clampTop(writtenTop);
    return moved
  }
  function compensateAnchor(activeAnchor,{includeUserScroll=true,fallbackToTop=false}={}){
    if(!activeAnchor||jumpingToBottom)return false;
    const resolved=resolveAnchor(activeAnchor),rawTop=view.scrollTop;
    let target=activeAnchor.top;
    if(resolved){
      const offset=resolved.rect.top-view.getBoundingClientRect().top;
      const layoutShift=rawTop+offset-resolved.docTop;
      if(includeUserScroll){
        if(Math.abs(layoutShift)<=1)return false;
        const clampedLoss=Math.max(0,activeAnchor.top-clampTop(activeAnchor.top));
        target=rawTop+layoutShift+clampedLoss;
      }else{
        if(Math.abs(offset-resolved.offset)<=1)return false;
        target=rawTop+offset-resolved.offset;
      }
    }else if(!fallbackToTop||Math.abs(clampTop(rawTop)-target)<=1)return false;
    if(Math.abs(rawTop-clampTop(target))<=1)return false;
    const moved=write(target);
    if(moved&&touching)touchStartTop+=view.scrollTop-rawTop;
    return moved
  }
  function refreshAnchor(){
    const moved=compensateAnchor(anchor);
    anchor=capture();
    return moved
  }
  function apply(){
    if(jumpingToBottom)return;
    if(touching||!following||preservingViewport)refreshAnchor();
    else{write(view.scrollHeight);anchor=null;hasNewWhileAway=false}
    syncJumpButton();
  }
  function schedule(){
    if(touching){touchPendingApply=true;return}
    cancelAnimationFrame(frame);
    frame=requestAnimationFrame(()=>{frame=0;apply()})
  }
  function stopFollowing(){
    clearJumpState();
    if(!refreshAnchor())writtenTop=null;
    following=false;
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
    if(following&&!preservingViewport&&!hasUserIntent){
      if(touching)refreshAnchor();
      return
    }
    if(writtenTop!==null&&Math.abs(view.scrollTop-writtenTop)<=WRITE_EPS){
      if(touching&&!touchHasCoords&&!touchScrolledUp)touchStartTop=curTop;
      if(touching||!following||preservingViewport)refreshAnchor();
      return
    }
    writtenTop=null;
    const movedUp=curTop<prevTop-1;
    if(touching&&!touchHasCoords&&(movedUp||curTop<clampTop(touchStartTop)-1))touchScrolledUp=true;
    if(jumpingToBottom){
      if(gap()<BOTTOM_EPS){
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
      else if(touching)refreshAnchor();
      return
    }
    // A scroll event can precede the resize observer for this frame.
    refreshAnchor();
    following=gap()<BOTTOM_EPS&&!touchScrolledUp&&!(hasUserIntent&&movedUp);
    if(following)hasNewWhileAway=false;
    if(following&&!preservingViewport&&!touching)anchor=null;
    syncJumpButton();
  },{passive:true});
  function scrollUpFromInput(){
    userIntentUntil=Date.now()+800;
    stopFollowing()
  }
  view.addEventListener('wheel',event=>{if(event.deltaY<0)scrollUpFromInput()},{passive:true});
  view.addEventListener('touchstart',event=>{
    if(touching)return;
    clearJumpState();
    refreshAnchor();
    touching=true;
    touchStartTop=lastTop=clampTop(view.scrollTop);
    touchStartY=event?.touches?.[0]?.clientY;
    touchHasCoords=Number.isFinite(touchStartY);
    touchMoved=false;
    touchDraggedUp=false;
    touchScrolledUp=false;
    touchPendingApply=!!frame;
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
    refreshAnchor();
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
    if(following&&!preservingViewport)anchor=null;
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
  function contentSettled(){
    if(touching||!following||preservingViewport)refreshAnchor();
    if(following&&!preservingViewport)schedule();
    syncJumpButton();
  }
  content.addEventListener('load',contentSettled,true);
  content.addEventListener('error',contentSettled,true);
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
      const trackAnchor=touching||!following||preservingViewport;
      // A viewport-only change must not feed scrollTop writes back into WKWebView.
      if(geometryChanged&&!grew&&!shrank){
        if(trackAnchor)anchor=capture();
        syncJumpButton();
        return
      }
      if(trackAnchor){
        const moved=compensateAnchor(anchor);
        if(moved||geometryChanged||grew||shrank||!anchor?.el)anchor=capture();
      }
      if(following&&!preservingViewport){
        if(grew)schedule();
        else if(shrank&&!touching)writtenTop=view.scrollTop;
      }
      if(geometryChanged||grew||shrank)syncJumpButton();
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
    beforeRender(){
      if(touching||!following||preservingViewport)compensateAnchor(anchor);
      renderAnchor=capture();
    },
    isFollowing(){return following},
    afterRender({preserveViewport=false,hasNewMessages=false,keepAnchor=false}={}){
      if(keepAnchor){
        clearJumpState();
        cancelAnimationFrame(frame);
        frame=0;
        following=false;
        preservingViewport=false;
        compensateAnchor(renderAnchor||anchor,{includeUserScroll:touching||!renderAnchor,fallbackToTop:!!renderAnchor&&!touching});
        anchor=capture();
        renderAnchor=null;
        syncJumpButton();
        return
      }
      preservingViewport=preserveViewport&&!jumpingToBottom;
      if(hasNewMessages&&!following&&!preservingViewport&&!jumpingToBottom)hasNewWhileAway=true;
      if(!jumpingToBottom&&(touching||!following||preservingViewport)){
        compensateAnchor(renderAnchor||anchor,{includeUserScroll:touching||!renderAnchor,fallbackToTop:!!renderAnchor&&!touching});
        anchor=capture();
      }else if(!jumpingToBottom)apply();
      renderAnchor=null;
      if(following&&!preservingViewport&&!jumpingToBottom)schedule();
      syncJumpButton();
    },
    latest(){clearJumpState();preservingViewport=false;following=true;hasNewWhileAway=false;anchor=null;renderAnchor=null;apply();schedule()},
    detach(){preservingViewport=false;stopFollowing()},
    keepBottomIfNear(){
      if(!following||preservingViewport)return;
      schedule()
    }
  };
}
