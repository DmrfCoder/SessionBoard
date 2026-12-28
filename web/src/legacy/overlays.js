// Overlays above the conversation: the settings panel and the preview lightbox.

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

let popoverClickGuard=null;

function armPopoverClickGuard(event){
  popoverClickGuard={
    until:Date.now()+420,
    x:Number.isFinite(event?.clientX)?event.clientX:null,
    y:Number.isFinite(event?.clientY)?event.clientY:null,
  };
}

function consumePopoverDismissEvent(event){
  event?.preventDefault?.();
  event?.stopPropagation?.();
  event?.stopImmediatePropagation?.();
}

function shouldSwallowPopoverClick(event){
  if(!popoverClickGuard)return false;
  const g=popoverClickGuard;
  if(Date.now()>g.until){popoverClickGuard=null;return false}
  const hasPos=g.x!==null&&g.y!==null&&Number.isFinite(event?.clientX)&&Number.isFinite(event?.clientY);
  if(!hasPos||Math.hypot(event.clientX-g.x,event.clientY-g.y)<=32){
    popoverClickGuard=null;
    return true;
  }
  return false;
}

// Images in the conversation and the pending ones open over the page: tap/click to close, pinch or wheel to zoom and drag to pan.
let lightboxGallery=[],lightboxIndex=0,lightboxSwipeEnabled=false,lightboxSettleTimer=0;
let lightboxVisual=null;
let lightboxVideoController=null;

function isLightboxVideo(item){
  return item?.kind==='video'||/\.(?:mp4|mov|webm|m4v)(?:[?#]|$)/i.test(item?.src||'')
}

function stopLightboxVideo(){
  lightboxVideoController?.abort();lightboxVideoController=null;
  const video=$('lightbox-video');
  if(video){
    video.onloadedmetadata=null;video.onloadeddata=null;video.oncanplay=null;video.onerror=null;
    try{video.pause();video.removeAttribute('src');video.removeAttribute('poster');video.load()}catch(e){}
  }
  const stage=$('lightbox-video-stage');if(stage)stage.hidden=true;
  $('lightbox')?.classList?.remove?.('is-video')
}

async function showLightboxVideo(item){
  const controller=new AbortController();lightboxVideoController=controller;
  const video=$('lightbox-video'),stage=$('lightbox-video-stage'),loading=$('lightbox-video-loading'),error=$('lightbox-video-error');
  if(!video||!stage)return;
  if(item.poster)video.poster=item.poster;
  stage.hidden=false;
  $('lightbox').classList.add('is-video');
  $('lightbox-image').hidden=true;$('lightbox-image').removeAttribute('src');
  const visual=$('lightbox-visual');if(visual)visual.hidden=true;
  hideLightboxNeighbors();
  if(error){error.hidden=true;error.textContent=''}
  const report=({loaded,total})=>{
    if(controller.signal.aborted||lightboxVideoController!==controller||!loading)return;
    loading.hidden=false;loading.textContent=total>0?'正在加载视频… '+Math.min(100,Math.round(loaded*100/total))+'%':'正在加载视频…'
  };
  report({loaded:0,total:0});
  const current=()=>!controller.signal.aborted&&lightboxVideoController===controller;
  video.onloadedmetadata=video.onloadeddata=video.oncanplay=()=>{if(current()&&loading)loading.hidden=true};
  video.onerror=()=>{if(!current())return;if(loading)loading.hidden=true;
    if(error){error.hidden=false;error.textContent='视频无法播放，请下载原文件或使用支持此格式的浏览器'}
  };
  try{
    const src=!item.src.startsWith('blob:')&&typeof Tatai.net?.loadVideo==='function'?await Tatai.net.loadVideo(item.src,{signal:controller.signal,onProgress:report}):item.src;
    if(!current())return;
    video.src=src;
    // Calling play here keeps playback confined to this explicit user action.
    try{const playing=video.play();playing?.catch?.(()=>{if(current()&&loading)loading.hidden=true})}catch(e){if(loading)loading.hidden=true}
  }catch(e){
    if(!current())return;
    if(loading)loading.hidden=true;
    if(error){error.hidden=false;error.textContent=e.message||'视频加载失败，请重试'}
  }
}
let lightboxScale=1,lightboxTx=0,lightboxTy=0,lightboxSuppressClickUntil=0,lightboxSafariGesture=null;

function lightboxSlideStride(){
  const box=$('lightbox');
  const w=box?.clientWidth||(typeof window!=='undefined'?window.innerWidth:0)||400;
  return Math.max(240,w)+16;
}

function hideLightboxNeighbors(){
  for(const id of ['lightbox-prev-img','lightbox-next-img']){
    const el=$(id);
    if(!el)continue;
    el.hidden=true;
    if(el.style)el.style.transform='';
  }
}

function syncLightboxNeighbors(){
  const prevEl=$('lightbox-prev-img'),nextEl=$('lightbox-next-img');
  if(!prevEl&&!nextEl)return;
  if($('lightbox')?.classList?.contains('is-video')||!lightboxSwipeEnabled||lightboxGallery.length<=1||lightboxScale>1.02){
    hideLightboxNeighbors();
    return;
  }
  const stride=lightboxSlideStride();
  if(prevEl){
    const prevItem=lightboxIndex>0?lightboxGallery[lightboxIndex-1]:null;
    if(prevItem?.src&&!isLightboxVideo(prevItem)){
      prevEl.src=prevItem.src;
      prevEl.hidden=false;
      if(prevEl.style)prevEl.style.transform='translate3d('+(-stride)+'px,0,0)';
    }else{
      prevEl.hidden=true;
      prevEl.removeAttribute?.('src');
      if(prevEl.style)prevEl.style.transform='';
    }
  }
  if(nextEl){
    const nextItem=lightboxIndex<lightboxGallery.length-1?lightboxGallery[lightboxIndex+1]:null;
    if(nextItem?.src&&!isLightboxVideo(nextItem)){
      nextEl.src=nextItem.src;
      nextEl.hidden=false;
      if(nextEl.style)nextEl.style.transform='translate3d('+stride+'px,0,0)';
    }else{
      nextEl.hidden=true;
      nextEl.removeAttribute?.('src');
      if(nextEl.style)nextEl.style.transform='';
    }
  }
}

function positionLightboxCarousel(dx){
  const stride=lightboxSlideStride();
  const r=v=>Math.round(v*100)/100;
  const image=$('lightbox-image'),prevEl=$('lightbox-prev-img'),nextEl=$('lightbox-next-img');
  if(image?.style)image.style.transform='translate3d('+r(dx)+'px,0,0)';
  if(prevEl&&!prevEl.hidden&&prevEl.style)prevEl.style.transform='translate3d('+r(dx-stride)+'px,0,0)';
  if(nextEl&&!nextEl.hidden&&nextEl.style)nextEl.style.transform='translate3d('+r(dx+stride)+'px,0,0)';
}

function clearLightboxSwipeClasses(){
  if(lightboxSettleTimer){clearTimeout(lightboxSettleTimer);lightboxSettleTimer=0}
  const box=$('lightbox');
  box?.classList?.remove?.('is-swiping','is-settling','is-snap-back','is-slide-next','is-slide-prev');
}

function finishLightboxSettle(){
  const hadTimer=!!lightboxSettleTimer;
  clearLightboxSwipeClasses();
  if(lightboxScale<=1.02){
    const image=$('lightbox-image');
    if(image?.style&&hadTimer)image.style.transform='';
    syncLightboxNeighbors();
  }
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
  syncLightboxNeighbors();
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
  if(lightboxScale>1.02)hideLightboxNeighbors();
}

function renderLightboxCurrent(){
  const box=$('lightbox'),image=$('lightbox-image');
  if(!box||!image||!lightboxGallery.length)return;
  const cur=lightboxGallery[lightboxIndex]||lightboxGallery[0];
  stopLightboxVideo();
  if(isLightboxVideo(cur))box.classList.add('is-video');
  resetLightboxZoom();
  if(isLightboxVideo(cur))showLightboxVideo(cur);
  else{image.hidden=false;image.src=cur.src;image.alt=cur.alt||'图片'}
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

function showLightbox(box,wasHidden){
  lightboxSuppressClickUntil=0;
  box.hidden=false;
  if(wasHidden&&!draft&&!history.state?.sbLightbox)history.pushState({...(history.state||{}),sbLightbox:true},'',location.pathname+location.search);
  $('lightbox-close')?.focus?.()
}

function unmountVisualLightbox(box){
  const visual=lightboxVisual;
  if(!visual)return null;
  lightboxVisual=null;
  visual.unmount?.();
  $('lightbox-visual').hidden=true;
  $('lightbox-image').hidden=false;
  box.classList.remove('is-visual');
  box.setAttribute('aria-label',visual.previousLabel);
  return visual.trigger;
}

function openVisualLightbox(rawHtml,title){
  const box=$('lightbox'),stage=$('lightbox-visual'),visual=Tatai.visual;
  if(!stage||!visual)return;
  const wasHidden=box.hidden;
  stopLightboxVideo();
  unmountVisualLightbox(box);
  const preview={previousLabel:box.getAttribute('aria-label')||'',trigger:document.activeElement};
  lightboxVisual=preview;
  lightboxGallery=[];
  lightboxIndex=0;
  lightboxSwipeEnabled=false;
  resetLightboxZoom();
  for(const id of ['lightbox-image','lightbox-prev','lightbox-next','lightbox-caption']){
    const node=$(id);
    if(node)node.hidden=true;
  }
  stage.hidden=false;
  box.classList.add('is-visual');
  box.setAttribute('aria-label',title);
  showLightbox(box,wasHidden);
  preview.unmount=visual.mountHtml(stage,rawHtml,{title,mode:'lightbox',
    onEscape:()=>closeLightbox(),onError:()=>closeLightbox()
  });
}

function openLightbox(src,alt,gallery=null,index=0,opts=null){
  const box=$('lightbox'),wasHidden=box.hidden;
  unmountVisualLightbox(box);
  if(Array.isArray(gallery)&&gallery.length>0){
    lightboxGallery=gallery.map(item=>({...item,src:item.src,alt:item.alt||'图片'}));
    lightboxIndex=Number.isInteger(index)?Math.max(0,Math.min(lightboxGallery.length-1,index)):0;
  }else{
    lightboxGallery=[{src,alt:alt||'图片'}];
    lightboxIndex=0;
  }
  lightboxSwipeEnabled=!!(lightboxGallery.length>1&&opts?.swipe!==false);
  renderLightboxCurrent();
  showLightbox(box,wasHidden);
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
  if(opts?.fromSwipe&&!isLightboxVideo(lightboxGallery[lightboxIndex])&&typeof requestAnimationFrame==='function'){
    const box=$('lightbox'),image=$('lightbox-image');
    const prevEl=$('lightbox-prev-img'),nextEl=$('lightbox-next-img');
    const stride=lightboxSlideStride();
    const startDx=Number.isFinite(opts.dragDx)?opts.dragDx:0;
    const incomingStart=(delta>0?stride:-stride)+startDx;
    const outEl=delta>0?prevEl:nextEl;
    const unusedEl=delta>0?nextEl:prevEl;
    const outEnd=delta>0?-stride:stride;
    clearLightboxSwipeClasses();
    if(unusedEl)unusedEl.hidden=true;
    if(image?.style)image.style.transform='translate3d('+Math.round(incomingStart*100)/100+'px,0,0)';
    if(outEl&&!outEl.hidden&&outEl.style)outEl.style.transform='translate3d('+Math.round(startDx*100)/100+'px,0,0)';
    if(box)void box.offsetWidth;
    requestAnimationFrame(()=>{
      if(!box||box.hidden||lightboxScale>1.02)return;
      box.classList?.add?.('is-settling');
      if(image?.style)image.style.transform='translate3d(0px,0,0)';
      if(outEl&&!outEl.hidden&&outEl.style)outEl.style.transform='translate3d('+outEnd+'px,0,0)';
      if(typeof setTimeout==='function'){
        lightboxSettleTimer=setTimeout(()=>{
          lightboxSettleTimer=0;
          if(box.hidden||lightboxScale>1.02)return;
          box.classList?.remove?.('is-settling');
          if(image?.style)image.style.transform='';
          syncLightboxNeighbors();
        },295);
      }
    });
  }
  return true;
}

function closeLightbox(fromHistory=false){
  const box=$('lightbox');
  if(box.hidden)return;
  box.hidden=true;
  stopLightboxVideo();
  const trigger=unmountVisualLightbox(box);
  if(trigger?.isConnected)trigger.focus();
  lightboxSuppressClickUntil=0;
  lightboxGallery=[];
  lightboxIndex=0;
  lightboxSwipeEnabled=false;
  resetLightboxZoom();
  hideLightboxNeighbors();
  $('lightbox-prev-img')?.removeAttribute?.('src');
  $('lightbox-next-img')?.removeAttribute?.('src');
  $('lightbox-image')?.removeAttribute?.('src');
  const prev=$('lightbox-prev'),next=$('lightbox-next'),cap=$('lightbox-caption');
  if(prev)prev.hidden=true;
  if(next)next.hidden=true;
  if(cap){cap.textContent='';cap.hidden=true}
  if(!fromHistory&&history.state?.sbLightbox&&history.length>1)history.back()
}

function attachmentGalleryItems(container){
  const nodes=[...container.querySelectorAll('a.attachment,img')];
  const items=[];
  for(const node of nodes){
    if(node.dataset?.mediaKind==='video'){
      const image=node.querySelector('img'),poster=image?.currentSrc||image?.src;
      items.push({node,src:node.dataset.mediaSrc,alt:node.dataset.mediaAlt||'视频',kind:'video',poster});continue
    }
    if(node.tagName?.toLowerCase()!=='img'||node.closest?.('.host-icon,.is-fallback,.attachment-video'))continue;
    const src=node.currentSrc||node.src;if(src)items.push({node,src,alt:node.alt||'图片'})
  }
  return items
}

function handleAttachmentLightboxClick(event){
  if(event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;
  const attachment=event.target?.closest?.('#messages a.attachment');
  const video=attachment?.dataset?.mediaKind==='video';
  const image=attachment?.querySelector('img')||event.target?.closest?.('#messages img,#pending-photos img');
  if(!video&&(!image||image.closest?.('.host-icon')||image.closest?.('.is-fallback')))return;
  if(image?.closest?.('.pending-photo.is-video'))return;
  const src=video?attachment.dataset.mediaSrc:(image.currentSrc||image.src);if(!src)return;
  event.preventDefault();event.stopPropagation();
  const msg=(video?attachment:image).closest?.('.message');
  if(msg&&typeof msg.querySelectorAll==='function'){
    const list=attachmentGalleryItems(msg),idx=list.findIndex(item=>item.node===(video?attachment:image));
    if(list.length){openLightbox(src,video?attachment.dataset.mediaAlt:image.alt,list,Math.max(0,idx),{swipe:true});return}
  }
  const pendingWrap=image?.closest?.('#pending-photos');
  if(pendingWrap&&typeof pendingPhotos!=='undefined'&&pendingPhotos.length){
    const gallery=pendingPhotos.map(p=>({src:p.url,alt:p.file.name,...(isVideoMedia(p)?{kind:'video'}:{})}));
    const idx=pendingPhotos.findIndex(p=>p.url===src);
    openLightbox(src,image.alt,gallery,Math.max(0,idx),{swipe:true});return
  }
  if(pendingWrap&&typeof pendingWrap.querySelectorAll==='function'){
    const list=[...pendingWrap.querySelectorAll('img')].filter(imgEl=>!imgEl.closest?.('.is-video')&&(imgEl.currentSrc||imgEl.src));
    if(list.length>1){
      const gallery=list.map((imgEl,i)=>({src:imgEl.currentSrc||imgEl.src,alt:imgEl.alt||('图片 '+(i+1))}));
      const idx=list.indexOf(image);openLightbox(src,image.alt,gallery,idx>=0?idx:0,{swipe:true});return
    }
  }
  openLightbox(src,video?attachment.dataset.mediaAlt:image.alt,video?[{src,kind:'video',alt:attachment.dataset.mediaAlt}]:null)
}

function hasOpenOverlay(){
  return !!((typeof filePreviewOpen!=='undefined'&&filePreviewOpen)||detailMoreOpen||globalThis.Tatai?.quotaUsage?.isOpen()||!$('lightbox').hidden||!$('new-task-modal').hidden||!$('settings-panel').hidden||(typeof Tatai!=='undefined'&&Tatai.approvals?.isPermissionPanelOpen?.()))
}

function closeOverlays(fromHistory=false){
  closeLightbox(fromHistory);
  if(typeof closeFilePreview==='function')closeFilePreview(fromHistory);
  closeDetailMore();
  globalThis.Tatai?.quotaUsage?.close();
  $('new-task-modal').hidden=true;
  closeSettings();
  if(typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.closePermissionPanel==='function')Tatai.approvals.closePermissionPanel()
}

function closeTransientOverlays(){
  closeOverlays(true)
}
