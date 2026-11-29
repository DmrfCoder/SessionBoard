// Overlays above the conversation: the settings panel and the image lightbox.

function closeSettings(){
  if($('settings-panel').hidden)return;
  $('settings-panel').hidden=true;
  if($('settings-backdrop'))$('settings-backdrop').hidden=true;
  $('settings-toggle').setAttribute('aria-expanded','false')
}

let detailMoreOpen=false;

function closeDetailMore(){
  detailMoreOpen=false;
  const menu=$('detail-more-menu'),btn=$('detail-more-btn');
  if(menu)menu.hidden=true;
  if(btn)btn.setAttribute('aria-expanded','false')
}

function toggleDetailMore(){
  const menu=$('detail-more-menu'),btn=$('detail-more-btn');
  if(!menu||!btn)return;
  detailMoreOpen=menu.hidden;
  menu.hidden=!detailMoreOpen;
  btn.setAttribute('aria-expanded',String(detailMoreOpen))
}

// Images in the conversation and the pending ones open over the page: tap/click to close, pinch or wheel to zoom and drag to pan.
let lightboxGallery=[],lightboxIndex=0,lightboxSwipeEnabled=false;
let lightboxScale=1,lightboxTx=0,lightboxTy=0,lightboxSuppressClickUntil=0,lightboxSafariGesture=null;

function clearLightboxSwipeClasses(){
  const box=$('lightbox');
  box?.classList?.remove?.('is-swiping','is-snap-back','is-slide-next','is-slide-prev');
}

function resetLightboxZoom(){
  lightboxScale=1;
  lightboxTx=0;
  lightboxTy=0;
  lightboxSafariGesture=null;
  const box=$('lightbox'),image=$('lightbox-image');
  if(image?.style)image.style.transform='';
  box?.classList?.remove?.('actual');
  box?.classList?.remove?.('is-zoomed');
  box?.classList?.remove?.('is-panning');
  clearLightboxSwipeClasses();
}

function applyLightboxTransform(activePinch=false){
  const box=$('lightbox'),image=$('lightbox-image');
  const minScale=activePinch?0.75:1;
  lightboxScale=Math.min(5,Math.max(minScale,Number.isFinite(lightboxScale)?lightboxScale:1));
  if(lightboxScale<=1){
    lightboxTx=0;
    lightboxTy=0;
  }else if(image){
    const rect=typeof image.getBoundingClientRect==='function'?image.getBoundingClientRect():null;
    const baseW=image.offsetWidth||(rect&&lightboxScale>0?rect.width/lightboxScale:0);
    const baseH=image.offsetHeight||(rect&&lightboxScale>0?rect.height/lightboxScale:0);
    const viewW=box?.clientWidth||(typeof window!=='undefined'?window.innerWidth:0);
    const viewH=box?.clientHeight||(typeof window!=='undefined'?window.innerHeight:0);
    if(baseW>0&&baseH>0&&viewW>0&&viewH>0){
      const maxPanX=Math.max((baseW*Math.max(0,lightboxScale-1))/2,(baseW*lightboxScale-viewW)/2);
      const maxPanY=Math.max((baseH*Math.max(0,lightboxScale-1))/2,(baseH*lightboxScale-viewH)/2);
      lightboxTx=Math.min(maxPanX,Math.max(-maxPanX,lightboxTx));
      lightboxTy=Math.min(maxPanY,Math.max(-maxPanY,lightboxTy));
    }
  }
  if(image?.style){
    image.style.transform=(lightboxScale===1&&lightboxTx===0&&lightboxTy===0)
      ?''
      :'translate3d('+Math.round(lightboxTx*100)/100+'px,'+Math.round(lightboxTy*100)/100+'px,0) scale('+Math.round(lightboxScale*1000)/1000+')';
  }
  box?.classList?.toggle?.('is-zoomed',lightboxScale>1.02);
}

function renderLightboxCurrent(){
  const box=$('lightbox'),image=$('lightbox-image');
  if(!box||!image||!lightboxGallery.length)return;
  const cur=lightboxGallery[lightboxIndex]||lightboxGallery[0];
  image.src=cur.src;
  image.alt=cur.alt||'图片';
  resetLightboxZoom();
  const multi=lightboxGallery.length>1;
  const prev=$('lightbox-prev'),next=$('lightbox-next'),cap=$('lightbox-caption');
  if(prev)prev.hidden=!multi;
  if(next)next.hidden=!multi;
  if(cap){
    const label=cur.alt&&cur.alt!=='图片'?cur.alt:'';
    if(multi){
      cap.textContent=(lightboxIndex+1)+' / '+lightboxGallery.length+(label?' · '+label:'');
      cap.hidden=false;
    }else if(label){
      cap.textContent=label;
      cap.hidden=false;
    }else{
      cap.textContent='';
      cap.hidden=true;
    }
  }
}

function openLightbox(src,alt,gallery=null,index=0,opts=null){
  const box=$('lightbox'),wasHidden=box.hidden;
  if(Array.isArray(gallery)&&gallery.length>1){
    lightboxGallery=gallery.map(item=>({src:item.src,alt:item.alt||'图片'}));
    lightboxIndex=Number.isInteger(index)?Math.max(0,Math.min(lightboxGallery.length-1,index)):0;
  }else{
    lightboxGallery=[{src,alt:alt||'图片'}];
    lightboxIndex=0;
  }
  lightboxSwipeEnabled=!!(lightboxGallery.length>1&&opts?.swipe!==false);
  renderLightboxCurrent();
  lightboxSuppressClickUntil=0;
  box.hidden=false;
  if(wasHidden&&!draft&&!history.state?.sbLightbox)history.pushState({...(history.state||{}),sbLightbox:true},'',location.pathname+location.search);
  $('lightbox-close')?.focus?.()
}

function stepLightbox(delta,opts=null){
  if(lightboxGallery.length<=1)return false;
  const len=lightboxGallery.length;
  let nextIndex;
  if(opts?.clamp){
    nextIndex=lightboxIndex+delta;
    if(nextIndex<0||nextIndex>=len)return false;
  }else{
    nextIndex=((lightboxIndex+delta)%len+len)%len;
  }
  lightboxIndex=nextIndex;
  renderLightboxCurrent();
  if(opts?.fromSwipe){
    const box=$('lightbox');
    const cls=delta>0?'is-slide-next':'is-slide-prev';
    if(box?.classList){
      box.classList.remove('is-slide-next','is-slide-prev');
      void box.offsetWidth;
      box.classList.add(cls);
      if(typeof setTimeout==='function')setTimeout(()=>box.classList?.remove?.(cls),240);
    }
  }
  return true;
}

function closeLightbox(fromHistory=false){
  const box=$('lightbox');
  if(box.hidden)return;
  box.hidden=true;
  lightboxSuppressClickUntil=0;
  resetLightboxZoom();
  lightboxGallery=[];
  lightboxIndex=0;
  lightboxSwipeEnabled=false;
  $('lightbox-image')?.removeAttribute?.('src');
  const prev=$('lightbox-prev'),next=$('lightbox-next'),cap=$('lightbox-caption');
  if(prev)prev.hidden=true;
  if(next)next.hidden=true;
  if(cap){cap.textContent='';cap.hidden=true}
  if(!fromHistory&&history.state?.sbLightbox&&history.length>1)history.back()
}

function handleAttachmentLightboxClick(event){
  if(event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;
  const attachment=event.target?.closest?.('#messages a.attachment');
  const image=attachment?.querySelector('img')||event.target?.closest?.('#messages img,#pending-photos img');
  if(!image||image.closest?.('.host-icon')||image.closest?.('.is-fallback'))return;
  const src=image.currentSrc||image.src;
  if(!src)return;
  event.preventDefault();
  event.stopPropagation();
  const msg=image.closest?.('.message');
  if(msg&&typeof msg.querySelectorAll==='function'){
    const list=[...msg.querySelectorAll('img')].filter(imgEl=>!imgEl.closest?.('.host-icon')&&!imgEl.closest?.('.is-fallback')&&(imgEl.currentSrc||imgEl.src));
    if(list.length>1){
      const gallery=list.map(imgEl=>({src:imgEl.currentSrc||imgEl.src,alt:imgEl.alt||'图片'}));
      const idx=list.indexOf(image);
      openLightbox(src,image.alt,gallery,idx>=0?idx:0,{swipe:true});
      return;
    }
  }
  const pendingWrap=image.closest?.('#pending-photos');
  if(pendingWrap&&typeof pendingWrap.querySelectorAll==='function'){
    const list=[...pendingWrap.querySelectorAll('img')].filter(imgEl=>imgEl.currentSrc||imgEl.src);
    if(list.length>1){
      const gallery=list.map((imgEl,i)=>({src:imgEl.currentSrc||imgEl.src,alt:imgEl.alt||('图片 '+(i+1))}));
      const idx=list.indexOf(image);
      openLightbox(src,image.alt,gallery,idx>=0?idx:0,{swipe:true});
      return;
    }
  }
  openLightbox(src,image.alt)
}

function hasOpenOverlay(){
  return !!((typeof filePreviewOpen!=='undefined'&&filePreviewOpen)||detailMoreOpen||(typeof isQuotaPopoverOpen==='function'&&isQuotaPopoverOpen())||!$('lightbox').hidden||!$('new-task-modal').hidden||!$('settings-panel').hidden||(typeof Tatai!=='undefined'&&Tatai.approvals?.isPermissionPanelOpen?.()))
}

function closeOverlays(fromHistory=false){
  closeLightbox(fromHistory);
  if(typeof closeFilePreview==='function')closeFilePreview(fromHistory);
  closeDetailMore();
  if(typeof closeQuotaPopover==='function')closeQuotaPopover();
  $('new-task-modal').hidden=true;
  closeSettings();
  if(typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.closePermissionPanel==='function')Tatai.approvals.closePermissionPanel()
}

function closeTransientOverlays(){
  closeOverlays(true)
}
