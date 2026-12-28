// Event wiring of photos, quota titles, list modes and the composer form.

$('photo-picker').addEventListener('click',()=>$('photo-input').click());
for(const title of document.querySelectorAll('.quota-title[data-host]'))title.replaceChildren(hostIcon(title.dataset.host),document.createTextNode(title.dataset.label||'剩余'));
for(const iconSlot of document.querySelectorAll('.quota-pill-icon[data-host]'))iconSlot.replaceChildren(hostIcon(iconSlot.dataset.host));
for(const host of typeof QUOTA_HOSTS==='undefined'?[]:QUOTA_HOSTS){
  const trigger=$('quota-pill-'+host);
  trigger?.addEventListener('click',()=>{
    if(typeof isShareGuest==='function'&&isShareGuest())return;
    globalThis.Tatai?.quotaUsage?.open(host,{trigger,navigate:(id,read)=>navigateToTask(id,read)})
  })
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
  const files=[...data.items].filter(item=>item.kind==='file'&&(item.type.startsWith('image/')||item.type.startsWith('video/'))).map(item=>item.getAsFile()).filter(Boolean);
  if(!files.length)return;
  if(!data.types.includes('text/plain'))event.preventDefault();
  addPhotos(files.map((file,index)=>file.name&&file.name!=='image.png'?file:new File([file],'粘贴图片-'+(pendingPhotos.length+index+1)+'.'+(file.type.split('/')[1]||'png'),{type:file.type})))
});

$('send').addEventListener('mousedown',event=>{if(!$('send').disabled)event.preventDefault()});

$('form').addEventListener('submit',event=>{
  event.preventDefault();
  const isGuest=typeof isShareGuest==='function'&&isShareGuest();
  if(isGuest&&(typeof shareGuestInfo!=='function'||shareGuestInfo()?.mode!=='chat'))return;
  if($('send').disabled)return;
  if(draft&&!selected){sendDraft();return}
  if($('send').dataset.mode==='interrupt'){interruptCurrent();return}
  if($('send').dataset.mode==='force-stop'){forceStopCurrent();return}
  if($('send').dataset.mode==='cancel-stop'){cancelStopRequest();return}
  if($('send').dataset.mode==='cancel'){cancelQueued();return}
  const id=selected,prompt=$('prompt').value.trim();
  if(!id||(!prompt&&!pendingPhotos.length)||busy)return;
  const currentTask=Array.isArray(tasks)?tasks.find(x=>x.session_id===id):null;
  const hasActiveQuestion=typeof questionGroups!=='undefined'&&Array.isArray(questionGroups)&&questionGroups.some(g=>!(g?.desktop_only===true&&g?.can_continue_from_board!==true));
  const running=conversationIsRunning(currentTask,followup?.status)||currentTask?.team?.status==='running';
  const willQueue=!!(!hasActiveQuestion&&$('queued-panel')&&!isGuest&&currentTask?.provider!=='trae'&&running);
  const item={sessionId:id,requestId:newRequestId(),text:prompt,photos:pendingPhotos,imageIds:[],quote:quote?{...quote}:null,model:isGuest?'':chosenModel,effort:isGuest?'':chosenEffort,state:'pending',willQueue,error:'',baselineCount:(typeof conversationTotalCount==='function'?conversationTotalCount():serverMessages.length),createdAt:Date.now()/1000};
  const refs=typeof getActiveSessionRefs==='function'?getActiveSessionRefs():[];
  if(refs.length){
    item.referenced_sessions=refs;
    clearSessionRefsForKey('session:'+id)
  }
  if(typeof closeTeamMentionPopover==='function')closeTeamMentionPopover();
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
  conversationScroller.latest();
  renderConversation();
  showTask();
  sendFollowup(item)
});
