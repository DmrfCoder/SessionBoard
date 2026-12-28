// Event wiring of the preview lightbox.

document.addEventListener('click',event=>{
  if(typeof shouldSwallowPopoverClick==='function'&&shouldSwallowPopoverClick(event)){
    if(typeof consumePopoverDismissEvent==='function')consumePopoverDismissEvent(event);
  }
},true);
document.addEventListener('click',handleAttachmentLightboxClick,true);

function isLightboxControl(target){
  return !!target?.closest?.('#lightbox-prev,#lightbox-next,#lightbox-close');
}

function lightboxCenter(){
  const box=$('lightbox');
  const rect=typeof box?.getBoundingClientRect==='function'?box.getBoundingClientRect():null;
  if(rect&&rect.width>0&&rect.height>0)return {x:rect.left+rect.width/2,y:rect.top+rect.height/2};
  const w=box?.clientWidth||(typeof window!=='undefined'?window.innerWidth:0)||0;
  const h=box?.clientHeight||(typeof window!=='undefined'?window.innerHeight:0)||0;
  return {x:w/2,y:h/2};
}

$('lightbox').addEventListener('click',event=>{
  if(Date.now()<lightboxSuppressClickUntil)return;
  if(isLightboxControl(event.target)||event.target?.closest?.('#lightbox-visual,#lightbox-video-stage'))return;
  closeLightbox()
});

$('lightbox-close').addEventListener('click',event=>{event.stopPropagation();closeLightbox()});
$('lightbox-prev')?.addEventListener?.('click',event=>{event.stopPropagation();stepLightbox(-1)});
$('lightbox-next')?.addEventListener?.('click',event=>{event.stopPropagation();stepLightbox(1)});

let lightboxTouch=null;
function startLightboxPinch(touches){
  const t0=touches[0],t1=touches[1];
  const dist=Math.hypot(t1.clientX-t0.clientX,t1.clientY-t0.clientY);
  const mx=(t0.clientX+t1.clientX)/2,my=(t0.clientY+t1.clientY)/2;
  lightboxTouch={
    mode:'pinch',
    startDist:dist,
    startMx:mx,
    startMy:my,
    startScale:lightboxScale,
    startTx:lightboxTx,
    startTy:lightboxTy,
    startX:mx,
    startY:my,
    pinched:true,
    moved:false,
  };
}

$('lightbox')?.addEventListener?.('touchstart',event=>{
  const box=$('lightbox');
  if(box?.classList?.contains('is-visual')||box?.classList?.contains('is-video'))return;
  if(!box||box.hidden||box.classList?.contains('is-video'))return;
  const touches=event.touches;
  const count=touches?.length||0;
  if(count===0)return;
  if(count>=2){
    lightboxSafariGesture=null;
    if(typeof finishLightboxSettle==='function')finishLightboxSettle();
    box.classList?.remove?.('is-panning','is-swiping','is-settling','is-snap-back');
    if(lightboxScale<=1.02&&$('lightbox-image')?.style)$('lightbox-image').style.transform='';
    if(typeof hideLightboxNeighbors==='function')hideLightboxNeighbors();
    startLightboxPinch(touches);
    return;
  }
  if(isLightboxControl(event.target)){lightboxTouch=null;return}
  if(typeof finishLightboxSettle==='function')finishLightboxSettle();
  const t=touches[0];
  const canSwipe=lightboxScale<=1.02&&!box.classList?.contains('actual')&&typeof lightboxSwipeEnabled!=='undefined'&&lightboxSwipeEnabled&&typeof lightboxGallery!=='undefined'&&lightboxGallery.length>1;
  box.classList?.remove?.('is-snap-back','is-settling','is-slide-next','is-slide-prev');
  if(canSwipe&&typeof syncLightboxNeighbors==='function')syncLightboxNeighbors();
  lightboxTouch={
    mode:lightboxScale>1.02?'pan':(canSwipe?'swipe':'none'),
    startX:t.clientX,
    startY:t.clientY,
    startTime:Date.now(),
    startTx:lightboxTx,
    startTy:lightboxTy,
    axis:null,
    dx:0,
    visualDx:0,
    pinched:false,
    moved:false,
  };
},{passive:true});

$('lightbox')?.addEventListener?.('touchmove',event=>{
  const box=$('lightbox');
  if(!box||box.hidden||box.classList?.contains('is-video'))return;
  const touches=event.touches;
  const count=touches?.length||0;
  if(count>=2){
    event.preventDefault?.();
    if(!lightboxTouch||lightboxTouch.mode!=='pinch'||!(lightboxTouch.startDist>0)){
      box.classList?.remove?.('is-swiping','is-snap-back');
      startLightboxPinch(touches);
      return;
    }
    const t0=touches[0],t1=touches[1];
    const dist=Math.hypot(t1.clientX-t0.clientX,t1.clientY-t0.clientY);
    if(!(dist>0))return;
    const mx=(t0.clientX+t1.clientX)/2,my=(t0.clientY+t1.clientY)/2;
    const nextScale=Math.min(5,Math.max(0.75,lightboxTouch.startScale*(dist/lightboxTouch.startDist)));
    const center=lightboxCenter();
    const d0x=lightboxTouch.startMx-center.x,d0y=lightboxTouch.startMy-center.y;
    const d1x=mx-center.x,d1y=my-center.y;
    const ratio=nextScale/lightboxTouch.startScale;
    lightboxScale=nextScale;
    lightboxTx=d1x-ratio*(d0x-lightboxTouch.startTx);
    lightboxTy=d1y-ratio*(d0y-lightboxTouch.startTy);
    applyLightboxTransform(true);
    return;
  }
  if(count===1&&lightboxTouch&&lightboxTouch.mode==='pan'&&lightboxScale>1.02){
    event.preventDefault?.();
    const t=touches[0];
    const dx=t.clientX-lightboxTouch.startX,dy=t.clientY-lightboxTouch.startY;
    if(!lightboxTouch.moved&&Math.hypot(dx,dy)<=6)return;
    if(!lightboxTouch.moved){
      lightboxTouch.moved=true;
      box.classList?.add?.('is-panning');
    }
    lightboxTx=lightboxTouch.startTx+dx;
    lightboxTy=lightboxTouch.startTy+dy;
    applyLightboxTransform(false);
    return;
  }
  if(count===1&&lightboxTouch&&lightboxTouch.mode==='swipe'&&lightboxScale<=1.02&&typeof lightboxSwipeEnabled!=='undefined'&&lightboxSwipeEnabled&&typeof lightboxGallery!=='undefined'&&lightboxGallery.length>1){
    const t=touches[0];
    const dx=t.clientX-lightboxTouch.startX,dy=t.clientY-lightboxTouch.startY;
    if(!lightboxTouch.axis){
      if(Math.abs(dx)<8&&Math.abs(dy)<8)return;
      if(Math.abs(dx)>=Math.abs(dy)){
        lightboxTouch.axis='x';
        lightboxTouch.moved=true;
        box.classList?.add?.('is-swiping');
      }else{
        lightboxTouch.axis='y';
        return;
      }
    }
    if(lightboxTouch.axis!=='x')return;
    event.preventDefault?.();
    lightboxTouch.dx=dx;
    const atEdge=(lightboxIndex===0&&dx>0)||(lightboxIndex===lightboxGallery.length-1&&dx<0);
    const visualDx=atEdge?dx*0.28:dx;
    lightboxTouch.visualDx=visualDx;
    if(typeof positionLightboxCarousel==='function')positionLightboxCarousel(visualDx);
    else{
      const image=$('lightbox-image');
      if(image?.style)image.style.transform='translate3d('+Math.round(visualDx*100)/100+'px,0,0)';
    }
  }
},{passive:false});

function finishLightboxTouch(event,cancelled=false){
  const box=$('lightbox');
  if(!box||box.hidden||!lightboxTouch){
    lightboxTouch=null;
    box?.classList?.remove?.('is-panning','is-swiping');
    return;
  }
  const remaining=cancelled?0:(event.touches?.length||0);
  if(remaining>=2){
    const wasPinched=lightboxTouch.pinched;
    box.classList?.remove?.('is-swiping');
    startLightboxPinch(event.touches);
    lightboxTouch.pinched=wasPinched||true;
    return;
  }
  if(remaining===1){
    const rem=event.touches[0];
    const wasPinched=lightboxTouch.pinched;
    const wasMoved=lightboxTouch.moved;
    if(lightboxScale<1.02&&(lightboxScale!==1||lightboxTx!==0||lightboxTy!==0))resetLightboxZoom();
    else if(lightboxScale>1)applyLightboxTransform(false);
    lightboxTouch={
      mode:lightboxScale>1.02?'pan':'none',
      startX:rem.clientX,
      startY:rem.clientY,
      startTime:Date.now(),
      startTx:lightboxTx,
      startTy:lightboxTy,
      axis:null,
      dx:0,
      pinched:wasPinched,
      moved:wasMoved,
    };
    box.classList?.remove?.('is-panning','is-swiping');
    return;
  }
  const touch=lightboxTouch;
  lightboxTouch=null;
  box.classList?.remove?.('is-panning','is-swiping');
  let swiped=false;
  const canSwipeNow=!cancelled&&touch.mode==='swipe'&&touch.axis!=='y'&&!touch.pinched&&!box.classList?.contains('actual')&&lightboxScale<=1.02&&typeof lightboxSwipeEnabled!=='undefined'&&lightboxSwipeEnabled&&typeof lightboxGallery!=='undefined'&&lightboxGallery.length>1;
  if(canSwipeNow){
    const t=event.changedTouches?.[0];
    const dx=t?(t.clientX-touch.startX):(touch.dx||0);
    const dy=t?(t.clientY-touch.startY):0;
    const elapsed=Math.max(1,Date.now()-(touch.startTime||Date.now()));
    const velocity=Math.abs(dx)/elapsed;
    const horiz=touch.axis==='x'||Math.abs(dx)>Math.abs(dy)*1.15;
    const passed=horiz&&(Math.abs(dx)>=40||(Math.abs(dx)>=24&&velocity>=0.35));
    if(passed){
      const dragDx=touch.axis==='x'?(touch.visualDx||dx):0;
      swiped=stepLightbox(dx<0?1:-1,{clamp:true,fromSwipe:true,dragDx});
    }
  }
  if(!swiped&&touch.mode==='swipe'&&touch.axis==='x'){
    const image=$('lightbox-image');
    if(image?.style&&image.style.transform){
      if(!cancelled&&typeof requestAnimationFrame==='function'){
        box.classList?.add?.('is-settling');
        if(typeof positionLightboxCarousel==='function')positionLightboxCarousel(0);
        else image.style.transform='translate3d(0px,0,0)';
        if(typeof setTimeout==='function'){
          lightboxSettleTimer=setTimeout(()=>{
            lightboxSettleTimer=0;
            box.classList?.remove?.('is-settling');
            if(lightboxScale<=1.02){
              image.style.transform='';
              if(typeof syncLightboxNeighbors==='function')syncLightboxNeighbors();
            }
          },280);
        }
      }else{
        image.style.transform='';
        if(typeof syncLightboxNeighbors==='function')syncLightboxNeighbors();
      }
    }
  }
  if(lightboxScale<1.02&&(lightboxScale!==1||lightboxTx!==0||lightboxTy!==0)){
    resetLightboxZoom();
  }else if(lightboxScale>1){
    applyLightboxTransform(false);
  }
  if(touch.pinched||touch.moved||swiped){
    lightboxSuppressClickUntil=Date.now()+320;
  }
}

$('lightbox')?.addEventListener?.('touchend',event=>finishLightboxTouch(event,false),{passive:true});
$('lightbox')?.addEventListener?.('touchcancel',event=>finishLightboxTouch(event,true),{passive:true});
$('lightbox')?.addEventListener?.('gesturestart',event=>{
  const box=$('lightbox');
  if(box?.classList?.contains('is-visual')||box?.classList?.contains('is-video'))return;
  if(!box||box.hidden)return;
  event.preventDefault?.();
  if(lightboxTouch){lightboxSafariGesture=null;return}
  const center=lightboxCenter();
  const hasCursor=Number.isFinite(event.clientX)&&Number.isFinite(event.clientY);
  lightboxSafariGesture={
    startScale:lightboxScale,
    startTx:lightboxTx,
    startTy:lightboxTy,
    startDx:hasCursor?event.clientX-center.x:0,
    startDy:hasCursor?event.clientY-center.y:0,
  };
},{passive:false});

$('lightbox')?.addEventListener?.('gesturechange',event=>{
  const box=$('lightbox');
  if(box?.classList?.contains('is-visual')||box?.classList?.contains('is-video'))return;
  if(!box||box.hidden)return;
  event.preventDefault?.();
  if(lightboxTouch){lightboxSafariGesture=null;return}
  const g=lightboxSafariGesture;
  const rawScale=Number(event.scale);
  if(!g||!(rawScale>0))return;
  const nextScale=Math.min(5,Math.max(0.75,g.startScale*rawScale));
  const center=lightboxCenter();
  const hasCursor=Number.isFinite(event.clientX)&&Number.isFinite(event.clientY);
  const d1x=hasCursor?event.clientX-center.x:g.startDx;
  const d1y=hasCursor?event.clientY-center.y:g.startDy;
  const ratio=nextScale/g.startScale;
  lightboxScale=nextScale;
  lightboxTx=d1x-ratio*(g.startDx-g.startTx);
  lightboxTy=d1y-ratio*(g.startDy-g.startTy);
  applyLightboxTransform(true);
},{passive:false});

$('lightbox')?.addEventListener?.('gestureend',event=>{
  const box=$('lightbox');
  if(box?.classList?.contains('is-visual')||box?.classList?.contains('is-video'))return;
  if(!box||box.hidden){lightboxSafariGesture=null;return}
  event.preventDefault?.();
  const g=lightboxSafariGesture;
  lightboxSafariGesture=null;
  if(lightboxTouch||!g)return;
  if(lightboxScale<1.02&&(lightboxScale!==1||lightboxTx!==0||lightboxTy!==0)){
    resetLightboxZoom();
  }else if(lightboxScale>1){
    applyLightboxTransform(false);
  }
  lightboxSuppressClickUntil=Date.now()+320;
},{passive:false});

$('lightbox')?.addEventListener?.('wheel',event=>{
  const box=$('lightbox');
  if(box?.classList?.contains('is-visual')||box?.classList?.contains('is-video'))return;
  if(!box||box.hidden)return;
  event.preventDefault?.();
  if(event.ctrlKey&&lightboxSafariGesture)return;
  const dy=Number(event.deltaY)||0;
  if(!dy)return;
  const prevScale=lightboxScale;
  const factor=Math.exp(-dy*(event.ctrlKey?0.01:0.0025));
  const nextScale=Math.min(5,Math.max(1,prevScale*factor));
  if(nextScale<=1.02){
    resetLightboxZoom();
    return;
  }
  const center=lightboxCenter();
  const hasCursor=Number.isFinite(event.clientX)&&Number.isFinite(event.clientY);
  const dx=hasCursor?event.clientX-center.x:0;
  const dyOff=hasCursor?event.clientY-center.y:0;
  const ratio=nextScale/prevScale;
  lightboxScale=nextScale;
  lightboxTx=dx-ratio*(dx-lightboxTx);
  lightboxTy=dyOff-ratio*(dyOff-lightboxTy);
  applyLightboxTransform(false);
},{passive:false});

let lightboxMouseDrag=null;
$('lightbox')?.addEventListener?.('mousedown',event=>{
  const box=$('lightbox');
  if(box?.classList?.contains('is-visual')||box?.classList?.contains('is-video'))return;
  if(!box||box.hidden)return;
  if((event.button??0)!==0)return;
  if(isLightboxControl(event.target))return;
  if(lightboxScale<=1.02)return;
  event.preventDefault?.();
  lightboxMouseDrag={
    startX:event.clientX||0,
    startY:event.clientY||0,
    startTx:lightboxTx,
    startTy:lightboxTy,
    moved:false,
  };
});

document.addEventListener('mousemove',event=>{
  if(!lightboxMouseDrag)return;
  const box=$('lightbox');
  if(!box||box.hidden){
    lightboxMouseDrag=null;
    box?.classList?.remove?.('is-panning');
    return;
  }
  const dx=(event.clientX||0)-lightboxMouseDrag.startX;
  const dy=(event.clientY||0)-lightboxMouseDrag.startY;
  if(!lightboxMouseDrag.moved&&Math.hypot(dx,dy)<=6)return;
  if(!lightboxMouseDrag.moved){
    lightboxMouseDrag.moved=true;
    box.classList?.add?.('is-panning');
  }
  lightboxTx=lightboxMouseDrag.startTx+dx;
  lightboxTy=lightboxMouseDrag.startTy+dy;
  applyLightboxTransform(false);
});

function endLightboxMouseDrag(){
  if(!lightboxMouseDrag)return;
  const wasMoved=lightboxMouseDrag.moved;
  lightboxMouseDrag=null;
  const box=$('lightbox');
  box?.classList?.remove?.('is-panning');
  if(wasMoved&&box&&!box.hidden)lightboxSuppressClickUntil=Date.now()+250;
}

document.addEventListener('mouseup',endLightboxMouseDrag);
if(typeof window!=='undefined')window.addEventListener?.('blur',()=>{lightboxSafariGesture=null;endLightboxMouseDrag()});

$('detail-more-btn')?.addEventListener('click',event=>{event.stopPropagation();toggleDetailMore()});
$('open-app')?.addEventListener('click',()=>{closeDetailMore()});
const dismissDetailMoreIfOutside=event=>{
  if(!detailMoreOpen)return;
  const wrap=$('detail-more-wrap');
  if(wrap&&(wrap===event?.target||wrap.contains?.(event.target)))return;
  closeDetailMore();
  if(typeof consumePopoverDismissEvent==='function')consumePopoverDismissEvent(event);
  if(event?.type==='pointerdown'&&typeof armPopoverClickGuard==='function')armPopoverClickGuard(event);
};
document.addEventListener('pointerdown',dismissDetailMoreIfOutside,true);
document.addEventListener('click',dismissDetailMoreIfOutside,true);

$('question-close')?.addEventListener('click',()=>{if(typeof dismissQuestionPanel==='function')dismissQuestionPanel()});
$('queued-toggle')?.addEventListener('click',()=>{if(typeof toggleQueuedPanelCollapsed==='function')toggleQueuedPanelCollapsed()});
$('retry-turn-btn')?.addEventListener('click',()=>{if(typeof retryFailedTurn==='function')retryFailedTurn()});
$('carry-over-btn')?.addEventListener('click',()=>{if(typeof carryOverToFreshSession==='function')carryOverToFreshSession()});
$('reopen-question-btn')?.addEventListener('click',()=>{
  if($('reopen-question-btn')?.dataset?.mode==='nudge-question'){
    if(typeof nudgeMissingQuestionCard==='function')nudgeMissingQuestionCard();
    return
  }
  if(typeof reopenQuestionPanel==='function')reopenQuestionPanel()
});
$('detail-status')?.addEventListener('click',()=>{if(typeof questionGroups!=='undefined'&&questionGroups.length&&typeof isQuestionDismissed==='function'&&isQuestionDismissed()&&typeof reopenQuestionPanel==='function')reopenQuestionPanel()});

document.addEventListener('keydown',event=>{
  if(!$('lightbox').hidden&&typeof lightboxGallery!=='undefined'&&lightboxGallery.length>1&&(event.key==='ArrowLeft'||event.key==='ArrowRight')){
    event.preventDefault();
    stepLightbox(event.key==='ArrowRight'?1:-1);
    return;
  }
  if(event.key!=='Escape')return;
  if(!$('lightbox').hidden){event.preventDefault();closeLightbox()}
  else if(typeof filePreviewOpen!=='undefined'&&filePreviewOpen){event.preventDefault();closeFilePreview()}
  else if(detailMoreOpen){event.preventDefault();closeDetailMore()}
  else if(typeof titleEditSessionId!=='undefined'&&titleEditSessionId&&typeof cancelTitleEdit==='function'){event.preventDefault();cancelTitleEdit(true)}
  else if(typeof rowTitleEditSessionId!=='undefined'&&rowTitleEditSessionId&&typeof cancelRowTitleEdit==='function'){event.preventDefault();cancelRowTitleEdit(true)}
  else if($('question-panel')&&!$('question-panel').hidden&&typeof dismissQuestionPanel==='function'){event.preventDefault();dismissQuestionPanel()}
});
