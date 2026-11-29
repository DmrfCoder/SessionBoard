// Event wiring of the image lightbox.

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
  if(isLightboxControl(event.target))return;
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
  if(!box||box.hidden)return;
  const touches=event.touches;
  const count=touches?.length||0;
  if(count===0)return;
  if(count>=2){
    lightboxSafariGesture=null;
    box.classList?.remove?.('is-panning');
    startLightboxPinch(touches);
    return;
  }
  if(isLightboxControl(event.target)){lightboxTouch=null;return}
  const t=touches[0];
  lightboxTouch={
    mode:lightboxScale>1.02?'pan':'swipe',
    startX:t.clientX,
    startY:t.clientY,
    startTx:lightboxTx,
    startTy:lightboxTy,
    pinched:false,
    moved:false,
  };
},{passive:true});

$('lightbox')?.addEventListener?.('touchmove',event=>{
  const box=$('lightbox');
  if(!box||box.hidden)return;
  const touches=event.touches;
  const count=touches?.length||0;
  if(count>=2){
    event.preventDefault?.();
    if(!lightboxTouch||lightboxTouch.mode!=='pinch'||!(lightboxTouch.startDist>0)){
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
  }
},{passive:false});

function finishLightboxTouch(event,cancelled=false){
  const box=$('lightbox');
  if(!box||box.hidden||!lightboxTouch){
    lightboxTouch=null;
    box?.classList?.remove?.('is-panning');
    return;
  }
  const remaining=cancelled?0:(event.touches?.length||0);
  if(remaining>=2){
    const wasPinched=lightboxTouch.pinched;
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
      startTx:lightboxTx,
      startTy:lightboxTy,
      pinched:wasPinched,
      moved:wasMoved,
    };
    box.classList?.remove?.('is-panning');
    return;
  }
  const touch=lightboxTouch;
  lightboxTouch=null;
  box.classList?.remove?.('is-panning');
  let swiped=false;
  if(!cancelled&&touch.mode==='swipe'&&!touch.pinched&&!box.classList?.contains('actual')&&lightboxScale<=1.02&&typeof lightboxGallery!=='undefined'&&lightboxGallery.length>1){
    const t=event.changedTouches?.[0];
    if(t){
      const dx=t.clientX-touch.startX,dy=t.clientY-touch.startY;
      if(Math.abs(dx)>42&&Math.abs(dx)>Math.abs(dy)*1.3){
        stepLightbox(dx<0?1:-1);
        swiped=true;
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
  if(wrap&&!wrap.contains?.(event.target))closeDetailMore()
};
document.addEventListener('pointerdown',dismissDetailMoreIfOutside);
document.addEventListener('click',dismissDetailMoreIfOutside);

$('question-close')?.addEventListener('click',()=>{if(typeof dismissQuestionPanel==='function')dismissQuestionPanel()});
$('queued-toggle')?.addEventListener('click',()=>{if(typeof toggleQueuedPanelCollapsed==='function')toggleQueuedPanelCollapsed()});
$('retry-turn-btn')?.addEventListener('click',()=>{if(typeof retryFailedTurn==='function')retryFailedTurn()});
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
  else if(typeof isQuotaPopoverOpen==='function'&&isQuotaPopoverOpen()){event.preventDefault();closeQuotaPopover()}
  else if(typeof titleEditSessionId!=='undefined'&&titleEditSessionId&&typeof cancelTitleEdit==='function'){event.preventDefault();cancelTitleEdit(true)}
  else if(typeof rowTitleEditSessionId!=='undefined'&&rowTitleEditSessionId&&typeof cancelRowTitleEdit==='function'){event.preventDefault();cancelRowTitleEdit(true)}
  else if($('question-panel')&&!$('question-panel').hidden&&typeof dismissQuestionPanel==='function'){event.preventDefault();dismissQuestionPanel()}
});
