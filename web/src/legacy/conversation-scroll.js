// Scroll policy of the conversation pane, plus floating scroll-to-bottom jump pill.

// Keep one scroll policy across renders and asynchronous image/layout changes.
function createConversationScroller(view, content){
  let following=true,frame=0,writtenTop=null,anchor=null,touching=false,hasNewWhileAway=false;
  let contentHeight=0,viewWidth=0,viewHeight=0;
  const gap=()=>view.scrollHeight-view.clientHeight-view.scrollTop;
  const jumpBtn=()=>typeof document!=='undefined'&&typeof document.getElementById==='function'?document.getElementById('scroll-bottom-btn'):null;
  const jumpLabel=()=>typeof document!=='undefined'&&typeof document.getElementById==='function'?document.getElementById('scroll-bottom-label'):null;
  function syncJumpButton(){
    const btn=jumpBtn();
    if(!btn)return;
    const farUp=!following&&gap()>220;
    btn.hidden=!farUp;
    btn.classList?.toggle?.('has-new',farUp&&hasNewWhileAway);
    const lbl=jumpLabel();
    if(lbl)lbl.textContent=hasNewWhileAway?'有新消息':'回到底部';
  }
  function capture(){
    const top=view.getBoundingClientRect().top;
    const node=[...content.children].find(node=>node.getBoundingClientRect().bottom>top);
    return {key:node?.dataset.scrollKey,offset:node?node.getBoundingClientRect().top-top:0,top:view.scrollTop};
  }
  function write(top){
    const target=Math.max(0,Math.min(top,view.scrollHeight-view.clientHeight));
    // Rewriting an already-clamped bottom on iOS can move the visual viewport
    // and feed another resize/scroll cycle. Leave a stable position untouched.
    if(Math.abs(view.scrollTop-target)>1)view.scrollTop=target;
    writtenTop=view.scrollTop;
  }
  function apply(){
    if(touching)return;
    if(following){write(view.scrollHeight);anchor=null;hasNewWhileAway=false}
    else if(anchor){
      const node=[...content.children].find(node=>node.dataset.scrollKey===anchor.key);
      if(node)write(view.scrollTop+node.getBoundingClientRect().top-view.getBoundingClientRect().top-anchor.offset);
      else write(anchor.top);
    }
    syncJumpButton();
  }
  function schedule(){
    cancelAnimationFrame(frame);
    frame=requestAnimationFrame(()=>{frame=0;apply()})
  }
  function stopFollowing(){
    following=false;
    anchor=capture();
    writtenTop=null;
    cancelAnimationFrame(frame);
    frame=0;
    syncJumpButton();
  }
  const initialBtn=jumpBtn();
  if(initialBtn&&typeof initialBtn.addEventListener==='function'){
    initialBtn.addEventListener('click',()=>{
      following=true;
      hasNewWhileAway=false;
      anchor=null;
      try{view.scrollTo?.({top:view.scrollHeight,behavior:'smooth'})}catch(e){write(view.scrollHeight)}
      syncJumpButton();
    });
  }
  view.addEventListener('scroll',()=>{
    if(writtenTop!==null&&Math.abs(view.scrollTop-writtenTop)<1)return;
    writtenTop=null;
    following=gap()<2;
    if(following)hasNewWhileAway=false;
    anchor=following?null:capture();
    syncJumpButton();
  },{passive:true});
  view.addEventListener('wheel',event=>{if(event.deltaY<0)stopFollowing()},{passive:true});
  view.addEventListener('touchstart',()=>{touching=true;stopFollowing()},{passive:true});
  const finishTouch=()=>{touching=false;anchor=capture();syncJumpButton()};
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
      // Browser chrome, keyboard and composer resize are not new messages.
      // Writing scrollTop here can cause WKWebView to resize its viewport again.
      if(geometryChanged){if(!following)anchor=capture();syncJumpButton();return}
      if(grew){if(!following)hasNewWhileAway=true;schedule()}
    });
    observer.observe(view);
    observer.observe(content);
  }
  return {
    reset(){
      cancelAnimationFrame(frame);
      frame=0;
      following=true;
      hasNewWhileAway=false;
      touching=false;
      anchor=null;
      writtenTop=null;
      syncJumpButton();
    },
    beforeRender(){if(!following)anchor=capture()},
    afterRender(){apply();schedule()},
    latest(){following=true;hasNewWhileAway=false;anchor=null;apply();schedule()},
    keepBottomIfNear(){if(following){cancelAnimationFrame(frame);frame=requestAnimationFrame(()=>{frame=0;if(following&&!touching)apply()})}}
  };
}
