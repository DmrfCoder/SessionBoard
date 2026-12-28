// Sent follow-ups shown until the board's conversation contains them (the outbox).

// How many server messages already read as this sent item. The list can shrink and reorder while a
// turn settles (a next-step box merging into its final answer), so position alone is unreliable.
function landedCount(item){
  return serverMessages.filter(message=>message.role==='user'&&typeof message.text==='string'&&(item.text?(message.text===item.text||message.text.includes(item.text)):((item.photos?.length||item.images?.length||item.imageIds?.length)&&message.images?.length))).length
}

function optimisticItems(id){
  if(!optimisticBySession.has(id))optimisticBySession.set(id,[]);
  return optimisticBySession.get(id)
}

function updateClaudeDelivery(item,state,provider='claude'){
  if(state?.status==='moved'){
    item.state='moved';
    item.movedTo=state.moved_to||'';
    item.error='';
    return
  }
  if(['starting','running','completed','needs_approval'].includes(state?.status)){item.state='delivered';item.error='';return}
  if(state?.status==='canceled'||(state?.status==='failed'&&state?.stopped)){
    item.state='canceled';
    item.stopped=!!state?.stopped;
    item.error='';
    return
  }
  if(state?.status==='failed'){
    if(state?.delivery_uncertain){
      item.state='uncertain';
      item.error=state.error||'请在 '+hostVerifyName(provider)+' 中核对原会话，避免重复发送'
    }else{
      item.state='failed';
      item.retryFreshId=true;
      item.error=state.error||'CLI 执行失败，请重试'
    }
    return
  }
  item.state='queued';
  item.error=''
}

function nextStepNode(step){
  const box=document.createElement('div');
  box.className='next-step';
  if(step.recap){
    const recap=document.createElement('div');
    recap.className='next-step-recap';
    recap.textContent=step.recap;
    box.append(recap)
  }
  const ask=document.createElement('div');
  ask.className='next-step-ask';
  ask.textContent=step.ask;
  box.append(ask);
  const row=document.createElement('div');
  row.className='next-step-actions';
  const pending=optimisticItems(selected).some(x=>!['failed','canceled','uncertain','moved'].includes(x.state));
  let appOnly=false;
  for(const [index,action] of step.actions.entries()){
    const button=document.createElement('button');
    button.type='button';
    button.textContent=action.label;
    if(index===0)button.className='primary';
    if(action.app_action){
      appOnly=true;
      button.disabled=true;
      button.title='这一项要在 Claude App 里点'
    }else{
      button.disabled=pending;
      button.addEventListener('click',()=>{
        for(const other of row.querySelectorAll('button'))other.disabled=true;
        sendChoice(action.label)
      })
    }
    row.append(button)
  }
  box.append(row);
  if(appOnly){
    const note=document.createElement('div');
    note.className='next-step-note';
    note.textContent='灰色按钮是 Claude App 自身的操作，只能在 App 里点。';
    box.append(note)
  }
  return box
}

function sendChoice(text){
  const id=selected;
  if(!id||busy||(typeof isFollowupSubmitting==='function'&&isFollowupSubmitting(id)))return;
  const item={sessionId:id,requestId:newRequestId(),text,photos:[],imageIds:[],quote:null,model:'',effort:'',state:'pending',error:'',baselineCount:(typeof conversationTotalCount==='function'?conversationTotalCount():serverMessages.length),createdAt:Date.now()/1000};
  item.baselineMatches=landedCount(item);
  optimisticItems(id).push(item);
  conversationScroller.latest();
  renderConversation();
  showTask();
  sendFollowup(item)
}

const dismissedOutboxIds=new Map();

function outboxDismissKey(id,requestId){
  const scope=typeof activeComputerScope==='function'?activeComputerScope():'';
  return JSON.stringify([scope,id,requestId])
}

function isOutboxDismissed(id,requestId){
  const key=outboxDismissKey(id,requestId),entry=dismissedOutboxIds.get(key);
  if(entry?.until<=Date.now()){dismissedOutboxIds.delete(key);return false}
  return !!entry
}

async function dismissOutbox(item){
  const id=item.sessionId||selected,requestId=item.requestId;
  if(!id||!requestId||id!==selected||isOutboxDismissed(id,requestId))return;
  const key=outboxDismissKey(id,requestId);
  const inScope=()=>outboxDismissKey(id,requestId)===key;
  const visible=()=>selected===id&&inScope();
  const list=optimisticItems(id),index=list.findIndex(row=>row.requestId===requestId);
  if(index<0)return;
  const entry={until:Infinity};
  dismissedOutboxIds.set(key,entry);
  list.splice(index,1);
  renderConversation();
  try{
    const response=await fetch('/api/sessions/'+id+'/followup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dismiss:requestId})}).catch(error=>{
      // A receipt created on this browser can still be cleared when the host is unreachable.
      if(item.fromServer)throw error;
      return null
    });
    if(response&&!response.ok&&response.status!==404){
      const data=await readJson(response).catch(()=>({}));
      throw Error(data.error||'移除失败')
    }
    const settledMs=12000;
    entry.until=Date.now()+settledMs;
    setTimeout(()=>{if(dismissedOutboxIds.get(key)===entry)dismissedOutboxIds.delete(key)},settledMs)?.unref?.();
    if(typeof URL!=='undefined')for(const photo of item.photos||[]){
      URL.revokeObjectURL?.(photo.url);
      if(photo.posterUrl)URL.revokeObjectURL?.(photo.posterUrl)
    }
    if(response&&visible()&&typeof refreshFollowup==='function')void refreshFollowup({force:true})
  }catch(e){
    dismissedOutboxIds.delete(key);
    const target=inScope()?optimisticItems(id):list;
    if(!target.some(row=>row.requestId===requestId))target.splice(Math.min(index,target.length),0,item);
    if(visible()){renderConversation();showTask()}
    if(typeof reportComposerActionError==='function')reportComposerActionError(e.message||'移除失败',visible());
    else if(globalThis.Tatai?.toast?.show)globalThis.Tatai?.toast?.show?.(e.message||'移除失败','error');
    else if(visible()){
      followup={...(followup||{}),notice:e.message||'移除失败'};
      showTask()
    }else if(typeof showListNotice==='function')showListNotice(e.message||'移除失败')
  }
}

function optimisticNode(item){
  const section=document.createElement('section');
  const systemTrigger=item.system_trigger===true||String(item.requestId||'').startsWith('workflow_');
  const isMuted=['failed','canceled','uncertain'].includes(item.state);
  const head=document.createElement('div');
  head.className='message-head';
  const label=document.createElement('strong');
  label.textContent='使用者';
  const state=document.createElement('span');
  state.className='message-send-state'+(['failed','uncertain'].includes(item.state)?' failed':'');
  const queuedForLater=item.state==='queued'&&(item.willQueue===true||(typeof queuedMessages!=='undefined'&&queuedMessages?.some(row=>row?.request_id===item.requestId)));
  const sendText=item.state==='creating'?(item.progress||'正在创建会话…'):item.state==='sending'?(item.sendingVisible===false?'':(item.uploadingPhotos?(item.uploadProgress||(item.photos?.some(photo=>typeof isVideoMedia==='function'&&isVideoMedia(photo))?'正在上传视频…':'正在上传附件…')):'发送中…')):item.state==='queued'?(queuedForLater?'已排队':'发送中…'):item.state==='delivered'?'已送达':item.state==='canceled'?(item.stopped?'已停止':'已取消'):item.state==='moved'?'已转到新会话 →':item.state==='uncertain'?'送达结果待核对：'+item.error:item.state==='sent'?'已发送 · 等待同步':item.state==='failed'?'发送失败：'+(item.error||'请重试'):'';
  state.textContent=systemTrigger?(sendText||uiText('conversation.systemTriggerPending','待发送')):sendText;
  if(systemTrigger){
    section.className='message system-trigger is-pending'+(isMuted?' is-muted':'');
    section.dataset.kind='system_trigger';
    const triggerTypes={async_watch:['systemTriggerWatch','异步守望'],schedule:['systemTriggerSchedule','定时任务'],schedule_new:['systemTriggerScheduleNew','定时新建会话'],post_deploy_continue:['systemTriggerDeploy','部署后续跑'],workflow:['systemTriggerWorkflow','工作流触发'],gate_rework:['systemTriggerRework','终验返修'],async_review_fix:['systemTriggerReviewFix','后台审查修复']};
    const triggerKind=Object.hasOwn(triggerTypes,item.triggerKind)?item.triggerKind:'workflow';
    section.dataset.triggerKind=triggerKind;
    head.className='system-trigger-summary';
    label.className='system-trigger-badge';
    const [labelKey,labelFallback]=triggerTypes[triggerKind];
    label.textContent=uiText('conversation.'+labelKey,labelFallback);
    state.classList.add('system-trigger-send-state');
    state.title=state.textContent;
    const text=document.createElement('span');
    text.className='system-trigger-summary-text';
    text.textContent=item.text||'';
    text.title=text.textContent;
    head.append(label,text,state);
  }else{
    section.className='message user optimistic'+(isMuted?' is-muted':'')+(sendText?' has-send-status':'')+(item.state==='sending'?' is-optimistic-pending':'');
    head.append(label,state);
  }
  if(item.state==='sending')section.setAttribute('aria-busy','true');
  if(!systemTrigger&&Number.isFinite(item.createdAt)&&item.createdAt>=1e9){
    const d=new Date(item.createdAt>1e11?item.createdAt:item.createdAt*1000);
    if(!Number.isNaN(d.getTime())){
      const time=typeof formatMessageTime==='function'?formatMessageTime(d.getTime()):
        (typeof dateTime!=='undefined'?dateTime?.format?.(d):'');
      if(time){
        const when=document.createElement('span');
        when.className='message-time';
        when.textContent=time;
        head.append(when)
      }
    }
  }
  if(item.state==='moved'&&item.movedTo){
    const target=item.movedTo;
    state.classList.add('moved-link');
    state.setAttribute('role','link');
    state.title='打开接手这条追问的新会话';
    state.addEventListener('click',()=>{navigateToTask(target,true);refresh()})
  }
  if(!systemTrigger&&item.state==='failed'){
    const retry=document.createElement('button');
    retry.className='retry-button';
    retry.type='button';
    retry.textContent='重试';
    retry.addEventListener('click',()=>{
      item.retryOf=item.requestId;
      item.retryFreshId=true;
      return sendFollowup(item)
    });
    head.append(retry)
  }
  if(item.state==='failed'||item.state==='canceled'||item.state==='uncertain'){
    const dismiss=document.createElement('button');
    dismiss.className='dismiss-button';
    dismiss.type='button';
    dismiss.textContent='移除';
    dismiss.title=item.state==='uncertain'?'移除这条待核对记录':'从所有设备移除这条未执行的追问记录';
    dismiss.addEventListener('click',()=>dismissOutbox(item));
    head.append(dismiss)
  }
  if(systemTrigger){
    section.append(head);
    return section
  }
  const bubble=document.createElement('div');
  bubble.className='bubble markdown';
  if(item.quote){
    const cited=document.createElement('div');
    cited.className='quote-preview';
    const text=document.createElement('div');
    text.className='quote-preview-text';
    text.textContent='引用 '+(item.quote.role==='user'?'使用者':providerName(selectedProvider()))+'：'+item.quote.text;
    cited.append(text);
    bubble.append(cited)
  }
  const content=document.createElement('div');
  if(typeof sessionRefChipsNode==='function'){
    const refs=sessionRefChipsNode(item.referenced_sessions);
    if(refs)bubble.append(refs)
  }
  const sid=typeof selected!=='undefined'&&selected?selected:'';
  if(typeof renderMarkdown==='function'){
    renderMarkdown(content,item.text||'',[],{foldPrefix:sid+':outbox:'+(item.requestId||''),sessionId:sid});
  }else{
    content.textContent=item.text||'';
  }
  bubble.append(content);
  if(item.photos?.length){
    const attachments=document.createElement('div');
    attachments.className='attachments';
    for(const photo of item.photos){
      if(typeof isVideoMedia==='function'&&isVideoMedia(photo)&&typeof videoAttachmentNode==='function'){
        attachments.append(videoAttachmentNode({url:photo.url,kind:'video',alt:photo.file?.name||'视频',
          poster_url:photo.serverPosterUrl||photo.posterUrl||'',duration:photo.duration,size:photo.file?.size}));
        continue
      }
      const image=document.createElement('img');
      image.src=photo.url;
      image.alt=photo.file.name;
      const wrap=document.createElement('div');
      wrap.className='attachment';
      wrap.append(image);
      attachments.append(wrap)
    }
    bubble.append(attachments)
  }else if(item.images?.length){
    const attachments=document.createElement('div');
    attachments.className='attachments';
    for(const img of item.images){
      if(typeof isVideoAttachment==='function'&&isVideoAttachment(img)&&typeof videoAttachmentNode==='function'){
        attachments.append(videoAttachmentNode(img));
        continue
      }
      const link=document.createElement('a');
      link.className='attachment';
      link.target='_blank';
      link.rel='noopener noreferrer';
      const preview=document.createElement('img');
      preview.alt=img.alt||'图片';
      preview.decoding='async';
      if(typeof attachManagedImage==='function'){
        attachManagedImage(preview,link,img.url,{onUrl:url=>{link.href=url}});
      }else{
        Tatai.net.image(img.url,url=>{link.href=url;preview.src=url});
        if(!/^(?:blob|data):/i.test(preview.getAttribute?.('src')||preview.src||''))preview.loading='lazy';
      }
      const caption=document.createElement('span');
      caption.textContent=img.alt||'图片';
      link.append(preview,caption);
      attachments.append(link)
    }
    bubble.append(attachments)
  }
  section.append(head,bubble);
  return section
}
