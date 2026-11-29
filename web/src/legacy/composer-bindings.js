// Event wiring of photos, quota titles, list modes and the composer form.

$('photo-picker').addEventListener('click',()=>$('photo-input').click());
for(const title of document.querySelectorAll('.quota-title[data-host]'))title.replaceChildren(hostIcon(title.dataset.host),document.createTextNode(title.dataset.label||'剩余'));
for(const iconSlot of document.querySelectorAll('.quota-pill-icon[data-host]'))iconSlot.replaceChildren(hostIcon(iconSlot.dataset.host));
$('quota-summary-bar')?.addEventListener('click',event=>{
  event?.stopPropagation?.();
  if(typeof toggleQuotaPopover==='function'){toggleQuotaPopover();return}
  const detail=$('quotas-detail'),bar=$('quota-summary-bar');
  if(!detail||!bar)return;
  const expanded=detail.hidden;
  detail.hidden=!expanded;
  bar.setAttribute('aria-expanded',String(expanded))
});
const dismissQuotaBackdrop=event=>{
  if(typeof isQuotaPopoverOpen==='function'&&!isQuotaPopoverOpen())return;
  if(typeof closeQuotaPopover==='function')closeQuotaPopover();
  if(typeof consumePopoverDismissEvent==='function')consumePopoverDismissEvent(event);
  else{event?.preventDefault?.();event?.stopPropagation?.()}
  if(event?.type==='pointerdown'&&typeof armPopoverClickGuard==='function')armPopoverClickGuard(event)
};
$('quota-backdrop')?.addEventListener('pointerdown',dismissQuotaBackdrop);
$('quota-backdrop')?.addEventListener('click',dismissQuotaBackdrop);
if(typeof document!=='undefined'&&typeof document.addEventListener==='function'){
  const dismissQuotaIfOutside=event=>{
    if(typeof isQuotaPopoverOpen!=='function'||!isQuotaPopoverOpen())return;
    const target=event?.target;
    const detail=$('quotas-detail'),bar=$('quota-summary-bar');
    if(detail&&(detail===target||detail.contains?.(target)))return;
    if(bar&&(bar===target||bar.contains?.(target)))return;
    closeQuotaPopover();
    if(typeof consumePopoverDismissEvent==='function')consumePopoverDismissEvent(event);
    else{event?.preventDefault?.();event?.stopPropagation?.()}
    if(event?.type==='pointerdown'&&typeof armPopoverClickGuard==='function')armPopoverClickGuard(event)
  };
  document.addEventListener('pointerdown',dismissQuotaIfOutside,true);
  document.addEventListener('click',dismissQuotaIfOutside,true);
}
if(typeof window!=='undefined'&&typeof window.addEventListener==='function'){
  window.addEventListener('resize',()=>{if(typeof isQuotaPopoverOpen==='function'&&isQuotaPopoverOpen()&&typeof positionQuotaPopover==='function')positionQuotaPopover()})
}
for(const button of document.querySelectorAll('.list-mode button'))button.addEventListener('click',()=>setListMode(button.dataset.mode));

$('photo-input').addEventListener('change',event=>{
  const files=[...event.target.files];
  event.target.value='';
  addPhotos(files)
});

// Command+V / Ctrl+V: pasted screenshots and copied image files join the pending photos.
$('prompt').addEventListener('paste',event=>{
  const data=event.clipboardData;
  if(!data||!(selected||draft))return;
  const files=[...data.items].filter(item=>item.kind==='file'&&item.type.startsWith('image/')).map(item=>item.getAsFile()).filter(Boolean);
  if(!files.length)return;
  if(!data.types.includes('text/plain'))event.preventDefault();
  addPhotos(files.map((file,index)=>file.name&&file.name!=='image.png'?file:new File([file],'粘贴图片-'+(pendingPhotos.length+index+1)+'.'+(file.type.split('/')[1]||'png'),{type:file.type})))
});

$('send').addEventListener('mousedown',event=>{if(!$('send').disabled)event.preventDefault()});

$('form').addEventListener('submit',event=>{
  event.preventDefault();
  if($('send').disabled)return;
  if(draft&&!selected){sendDraft();return}
  if($('send').dataset.mode==='interrupt'){interruptCurrent();return}
  if($('send').dataset.mode==='force-stop'){forceStopCurrent();return}
  if($('send').dataset.mode==='cancel-stop'){cancelStopRequest();return}
  if($('send').dataset.mode==='cancel'){cancelQueued();return}
  const id=selected,prompt=$('prompt').value.trim();
  if(!id||(!prompt&&!pendingPhotos.length)||busy)return;
  if(typeof isShareGuest==='function'&&isShareGuest()&&typeof shareGuestInfo==='function'&&shareGuestInfo()?.mode!=='chat')return;
  const isGuest=typeof isShareGuest==='function'&&isShareGuest();
  const currentTask=Array.isArray(tasks)?tasks.find(x=>x.session_id===id):null;
  const hasActiveQuestion=typeof questionGroups!=='undefined'&&Array.isArray(questionGroups)&&questionGroups.some(g=>!(g?.desktop_only===true&&g?.can_continue_from_board!==true));
  const willQueue=!!(!hasActiveQuestion&&$('queued-panel')&&!isGuest&&currentTask?.provider!=='trae'&&(currentTask?.status==='running'||['starting','running','waiting_relay','waiting_session'].includes(followup?.status)));
  const item={sessionId:id,requestId:newRequestId(),text:prompt,photos:pendingPhotos,imageIds:[],quote:quote?{...quote}:null,model:isGuest?'':chosenModel,effort:isGuest?'':chosenEffort,state:'pending',willQueue,error:'',baselineCount:serverMessages.length,createdAt:Date.now()/1000};
  item.baselineMatches=landedCount(item);
  optimisticItems(id).push(item);
  pendingPhotos=[];
  if(typeof photoDrafts!=='undefined'&&photoDrafts)photoDrafts.clear(id,{revoke:false});
  $('photo-input').value='';
  renderPendingPhotos();
  $('prompt').value='';
  promptDrafts.save(id,'');
  schedulePromptResize();
  quote=null;
  renderConversation();
  conversationScroller.latest();
  showTask();
  sendFollowup(item)
});
