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

// Images in the conversation and the pending ones open over the page: tap to fit or show actual size.
function openLightbox(src,alt){
  const box=$('lightbox'),image=$('lightbox-image'),wasHidden=box.hidden;
  image.src=src;
  image.alt=alt||'图片';
  box.classList.remove('actual');
  box.hidden=false;
  if(wasHidden&&!draft&&!history.state?.sbLightbox)history.pushState({...(history.state||{}),sbLightbox:true},'',location.pathname+location.search);
  $('lightbox-close').focus()
}

function closeLightbox(fromHistory=false){
  const box=$('lightbox');
  if(box.hidden)return;
  box.hidden=true;
  $('lightbox-image').removeAttribute('src');
  if(!fromHistory&&history.state?.sbLightbox&&history.length>1)history.back()
}

function handleAttachmentLightboxClick(event){
  if(event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;
  const attachment=event.target?.closest?.('#messages a.attachment');
  const image=attachment?.querySelector('img')||event.target?.closest?.('#messages img,#pending-photos img');
  if(!image||image.closest?.('.host-icon'))return;
  event.preventDefault();
  event.stopPropagation();
  openLightbox(image.currentSrc||image.src,image.alt)
}

function hasOpenOverlay(){
  return !!((typeof filePreviewOpen!=='undefined'&&filePreviewOpen)||detailMoreOpen||!$('lightbox').hidden||!$('new-task-modal').hidden||!$('settings-panel').hidden||(typeof Tatai!=='undefined'&&Tatai.approvals?.isPermissionPanelOpen?.()))
}

function closeOverlays(fromHistory=false){
  closeLightbox(fromHistory);
  if(typeof closeFilePreview==='function')closeFilePreview(fromHistory);
  closeDetailMore();
  $('new-task-modal').hidden=true;
  closeSettings();
  if(typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.closePermissionPanel==='function')Tatai.approvals.closePermissionPanel()
}

function closeTransientOverlays(){
  closeOverlays(true)
}
