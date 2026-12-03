// Follow-up state of the open session and sending a follow-up.

async function refreshFollowup(){
  const id=selected,myEpoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  if(!id)return;
  try{
    const data=await fetchBoardJson('/api/sessions/'+id+'/followup');
    if(selected!==id||(typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch)))return;
    const prevFollowupRunning=['starting','running'].includes(followup?.status);
    followup=data.followup;
    const nextFollowupRunning=['starting','running'].includes(followup?.status);
    let rendered=false;
    let queueChanged=false;
    if(typeof queuedMessages!=='undefined'){
      const nextQueue=Array.isArray(data.queued_messages)?data.queued_messages:(Array.isArray(followup?.queued_messages)?followup.queued_messages:[]);
      queueChanged=JSON.stringify(queuedMessages)!==JSON.stringify(nextQueue);
      queuedMessages=nextQueue;
    }
    const optimistic=optimisticItems(id),provider=selectedProvider();
    if(Array.isArray(data.outbox)){
      const changed=reconcileOutbox(id,data.outbox);
      const movedItem=followup?.status==='moved'?optimistic.find(item=>item.requestId===followup.client_request_id):null;
      if(movedItem&&movedItem.state!=='moved'){
        updateClaudeDelivery(movedItem,followup,provider);
        renderConversation();rendered=true
      }else if(changed){renderConversation();rendered=true}
    }else{
      const matched=optimistic.find(item=>item.requestId===followup?.client_request_id);
      if(matched&&matched.state!=='uncertain'&&hookQueuedProvider(provider)){
        updateClaudeDelivery(matched,followup,provider);
        renderConversation();rendered=true
      }else{
        if(matched&&matched.state==='sending'){
          matched.state=followup?.status==='failed'?'failed':'sent';
          renderConversation();rendered=true
        }
        if(matched&&followup?.status==='failed')matched.error=followup.error||'提交失败'
      }
    }
    if(!rendered&&(queueChanged||prevFollowupRunning!==nextFollowupRunning||(!nextFollowupRunning&&typeof messageNodes!=='undefined'&&messageNodes?.has?.('live-thinking')))){
      renderConversation()
    }
    showTask()
  }catch(e){}
}

function reconcileOutbox(id,outbox){
  const list=optimisticItems(id);
  const snap=items=>JSON.stringify(items.map(x=>[x.requestId,x.text,x.imageIds,x.images,x.quote,x.model,x.effort,x.state,x.stopped,x.error,x.baselineCount,x.baselineMatches,x.createdAt,x.updatedAt,x.movedTo]));
  const before=snap(list);
  const byId=new Map(list.map(x=>[x.requestId,x]));
  const retryingIds=new Set(list.filter(x=>x.state==='sending'&&x.retryOf).map(x=>x.retryOf));
  const serverIds=new Set(),next=[];
  const knownMessages=selected===id&&typeof serverMessages!=='undefined'?serverMessages:(typeof messageCache!=='undefined'?messageCache?.peek?.(id)?.messages:null);
  for(const row of outbox){
    if(!row||!row.requestId||retryingIds.has(row.requestId))continue;
    // An older outbox response may arrive after the corresponding transcript.
    if(['queued','sent','delivered'].includes(row.state)){
      const matched=Number.isInteger(row.baselineCount)||Number.isInteger(row.baselineMatches)
        ?itemAppearsInMessages(row,knownMessages)
        :knownMessages?.some(m=>m.role==='user'&&m.request_id===row.requestId);
      if(matched)continue
    }
    serverIds.add(row.requestId);
    const existing=byId.get(row.requestId);
    if(existing){
      if(existing.state!=='sending'){
        existing.text=row.text??existing.text??'';
        existing.imageIds=Array.isArray(row.imageIds)?row.imageIds.slice():(existing.imageIds||[]);
        existing.images=Array.isArray(row.images)?row.images:[];
        existing.quote=row.quote??null;
        existing.model=row.model||'';
        existing.effort=row.effort||'';
        existing.state=row.state;
        existing.stopped=!!row.stopped;
        existing.error=row.error||'';
        if(Number.isInteger(row.baselineCount))existing.baselineCount=row.baselineCount;
        if(Number.isInteger(row.baselineMatches))existing.baselineMatches=row.baselineMatches;
        if(Number.isFinite(row.createdAt))existing.createdAt=row.createdAt;
        if(Number.isFinite(row.updatedAt))existing.updatedAt=row.updatedAt;
        existing.fromServer=true;
        existing.fromOutbox=true;
        if(row.state==='failed')existing.retryFreshId=true
      }
      next.push(existing)
    }else{
      next.push({sessionId:id,requestId:row.requestId,text:row.text||'',photos:[],imageIds:Array.isArray(row.imageIds)?row.imageIds.slice():[],images:Array.isArray(row.images)?row.images:[],quote:row.quote||null,model:row.model||'',effort:row.effort||'',state:row.state,stopped:!!row.stopped,error:row.error||'',baselineCount:Number.isInteger(row.baselineCount)?row.baselineCount:(typeof serverMessages!=='undefined'?serverMessages.length:0),baselineMatches:Number.isInteger(row.baselineMatches)?row.baselineMatches:0,createdAt:Number.isFinite(row.createdAt)?row.createdAt:0,updatedAt:Number.isFinite(row.updatedAt)?row.updatedAt:0,fromServer:true,fromOutbox:true,retryFreshId:row.state==='failed'})
    }
  }
  for(const item of list){
    if(serverIds.has(item.requestId))continue;
    const activeAnswered=!!(item.answeredQuestion&&Array.isArray(tasks)&&tasks.find(t=>t.session_id===id)?.status==='running');
    // An immediate POST can be accepted into the outbox before the host starts it.
    const accepted=['sent','delivered'].includes(item.state)||(item.state==='queued'&&item.willQueue===false);
    const appeared=accepted&&itemAppearsInMessages(item,knownMessages);
    const keepLocal=item.state==='sending'||item.state==='pending'||item.state==='uncertain'||(accepted&&!appeared)||(activeAnswered&&!appeared)||(item.state==='failed'&&!item.fromServer)||(item.state==='moved'&&followup?.status==='moved'&&followup?.client_request_id===item.requestId);
    if(keepLocal)next.push(item);else{
      if(appeared&&typeof seedMatchedServerMessageImages==='function')seedMatchedServerMessageImages(item,knownMessages);
      if(typeof rememberSessionLocalPhotos==='function')rememberSessionLocalPhotos(id,item);
      for(const photo of item.photos||[])if(typeof URL!=='undefined'&&URL.revokeObjectURL)URL.revokeObjectURL(photo.url)
    }
  }
  next.sort((a,b)=>(a.createdAt||0)-(b.createdAt||0));
  list.splice(0,list.length,...next);
  return snap(list)!==before
}

function itemAppearsInMessages(item,msgs){
  if(!Array.isArray(msgs)||!msgs.length)return false;
  if(msgs.some(m=>m.role==='user'&&m.request_id&&m.request_id===item.requestId))return true;
  const matches=m=>m.role==='user'&&typeof m.text==='string'&&(item.text?(m.text===item.text||m.text.includes(item.text)):((item.photos?.length||item.images?.length||item.imageIds?.length)&&m.images?.length));
  if(item.baselineMatches!==undefined)return msgs.filter(matches).length>item.baselineMatches;
  return msgs.slice(item.baselineCount||0).some(matches)
}

function reconcileTasksPendingOutbox(sessionList){
  let selectedChanged=false;
  if(!Array.isArray(sessionList))return false;
  for(const task of sessionList){
    const sid=task?.session_id;
    if(!sid)continue;
    if(Array.isArray(task.pending_outbox)&&task.pending_outbox.length){
      const changed=reconcileOutbox(sid,task.pending_outbox);
      if(sid===selected&&changed)selectedChanged=true
    }else if(optimisticBySession.has(sid)){
      const list=optimisticBySession.get(sid);
      const cached=typeof messageCache!=='undefined'&&typeof messageCache?.peek==='function'?messageCache.peek(sid):null;
      if(cached&&cached.stamp&&cached.stamp===task.content_stamp){
        for(let idx=list.length-1;idx>=0;idx--){
          const item=list[idx];
          if(item.state==='sending'||item.state==='failed'||!(item.fromOutbox||item.fromServer))continue;
          if(itemAppearsInMessages(item,cached.messages)){
            if(typeof seedMatchedServerMessageImages==='function')seedMatchedServerMessageImages(item,cached.messages);
            for(const photo of item.photos||[])if(typeof URL!=='undefined'&&URL.revokeObjectURL)URL.revokeObjectURL(photo.url);
            list.splice(idx,1);
            if(sid===selected)selectedChanged=true
          }
        }
      }
    }
  }
  return selectedChanged
}

async function sendFollowup(item){
  const id=item.sessionId,provider=tasks.find(task=>task.session_id===id)?.provider,queuedHost=hookQueuedProvider(provider);
  if(busy||item.state==='sending'||(queuedHost&&!['pending','failed'].includes(item.state)))return;
  if(selected!==id)return;
  const prevRequestId=item.requestId,prevCreatedAt=item.createdAt,prevBaselineCount=item.baselineCount,prevBaselineMatches=item.baselineMatches;
  let retried=false;
  if(item.retryFreshId){
    retried=true;
    if(!item.retryOf)item.retryOf=item.requestId;
    item.requestId=typeof newRequestId==='function'?newRequestId():item.requestId+'_r';
    item.retryFreshId=false;
    item.createdAt=Date.now()/1000;
    if(typeof serverMessages!=='undefined'&&Array.isArray(serverMessages)){
      item.baselineCount=serverMessages.length;
      if(typeof landedCount==='function')item.baselineMatches=landedCount(item)
    }
  }
  interruptNotice='';
  busy=true;
  if(typeof busySlow!=='undefined')busySlow=false;
  item.state='sending';
  item.error='';
  const activeCompId=(typeof Tatai!=='undefined'&&typeof Tatai.computers?.activeId==='function')?(Tatai.computers.activeId()||''):'';
  const uploadTarget={targetKey:'session:'+id,compId:activeCompId,sessionId:id};
  const existingCount=item.imageIds?.length||0;
  const remainingPhotos=(item.photos||[]).slice(existingCount);
  const needsPhotoUpload=remainingPhotos.some(p=>!(p?.preUpload?.imageId&&p.preUpload.targetKey===uploadTarget.targetKey&&(p.preUpload.compId||'')===uploadTarget.compId));
  item.sendingVisible=false;
  item.uploadingPhotos=needsPhotoUpload;
  let sendingHintTimer=0;
  if(typeof setTimeout==='function'){
    sendingHintTimer=setTimeout(()=>{
      sendingHintTimer=0;
      if(item.state!=='sending')return;
      item.sendingVisible=true;
      if(typeof busySlow!=='undefined')busySlow=true;
      if(selected===id){renderConversation();showTask()}
    },380)
  }
  let requestPending=false,postedFollowup=false,clientRejected=false;
  if(retried&&typeof conversationScroller!=='undefined'&&conversationScroller?.latest)conversationScroller.latest();
  renderConversation();
  showTask();
  try{
    if(!item.imageIds)item.imageIds=[];
    if(typeof uploadPhotosConcurrently==='function'){
      await uploadPhotosConcurrently(item.photos||[],item.imageIds,photo=>Tatai.net.upload('/api/sessions/'+id+'/uploads',photo.file,photo.type),4,uploadTarget)
    }else{
      for(let i=item.imageIds.length;i<(item.photos?.length||0);i++){
        const photo=item.photos[i];
        const uploaded=await Tatai.net.upload('/api/sessions/'+id+'/uploads',photo.file,photo.type);
        const result=await readJson(uploaded);
        if(!uploaded.ok)throw Error(result.error||'图片上传失败');
        if(typeof seedLocalUploadedImage==='function'&&result.image_id){
          const url=(typeof result.url==='string'&&result.url.startsWith('/api/'))?result.url:(typeof sessionUploadImagePath==='function'?sessionUploadImagePath(id,result.image_id):'');
          seedLocalUploadedImage(url,photo.file)
        }
        item.imageIds.push(result.image_id)
      }
    }
    item.uploadingPhotos=false;
    if(item.sendingVisible&&selected===id)renderConversation();
    const body={prompt:item.text,image_ids:item.imageIds,client_request_id:item.requestId};
    if(item.quote)body.quote=item.quote;
    if(item.model)body.model=item.model;
    if(item.effort)body.effort=item.effort;
    if(item.retryOf)body.retry_of=item.retryOf;
    postedFollowup=true;
    requestPending=true;
    const response=await fetch('/api/sessions/'+id+'/followup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    clientRejected=typeof response?.status==='number'&&response.status>=400&&response.status<500;
    if(clientRejected)requestPending=false;
    const data=await readJson(response);
    requestPending=false;
    if(!response.ok){
      if(typeof response.status==='number'&&response.status<500&&prevRequestId!==item.requestId){
        item.requestId=prevRequestId;
        item.retryOf='';
        item.retryFreshId=true;
        item.createdAt=prevCreatedAt;
        item.baselineCount=prevBaselineCount;
        item.baselineMatches=prevBaselineMatches
      }
      throw Error(data.error||'提交失败')
    }
    if(data.delivery_uncertain&&!queuedHost)throw Error('上次请求可能已送达，未再次发送。请核查任务消息后决定是否重新发起。');
    item.fromServer=!data.answered_question;
    item.fromOutbox=!data.answered_question;
    item.retryOf='';
    item.willQueue=!!data.queued;
    item.answeredQuestion=!!data.answered_question;
    const defaultStatus=data.queued?'waiting_session':'starting';
    const nextFollowup=('followup' in data)?(data.followup||null):{status:defaultStatus,client_request_id:item.requestId};
    if(selected===id){
      followup=nextFollowup;
      if(typeof queuedMessages!=='undefined'){
        if(Array.isArray(data.queued_messages))queuedMessages=data.queued_messages;
        else if(Array.isArray(nextFollowup?.queued_messages))queuedMessages=nextFollowup.queued_messages;
      }
    }
    if(data.answered_question){
      item.state='sent';
      item.error='';
      if(selected===id&&typeof refreshQuestions==='function')refreshQuestions();
    }else if(queuedHost){
      if(data.delivery_uncertain){
        const uncertain={status:'failed',delivery_uncertain:true,client_request_id:item.requestId,error:'上次请求可能已送达，请在 '+hostVerifyName(provider)+' 中核对原会话，避免重复发送'};
        if(selected===id)followup=uncertain;
        updateClaudeDelivery(item,uncertain,provider)
      }else if(data.queued){
        item.state='queued';
        item.error=''
      }else{
        updateClaudeDelivery(item,nextFollowup||{status:defaultStatus,client_request_id:item.requestId},provider)
      }
    }else item.state=data.queued?'queued':'sent';
    chosenModel='';
    chosenEffort='';
    settingsSignature='';
    if(Array.isArray(data.outbox)&&!data.delivery_uncertain){
      reconcileOutbox(id,data.outbox);
      if(typeof refresh==='function')refresh()
    }else{
      await refreshFollowup()
    }
    if(selected===id&&typeof refreshMessages==='function')refreshMessages()
  }catch(e){
    item.willQueue=false;
    if((!postedFollowup||clientRejected)&&prevRequestId!==item.requestId){
      item.requestId=prevRequestId;
      item.retryOf='';
      item.retryFreshId=true;
      item.createdAt=prevCreatedAt;
      item.baselineCount=prevBaselineCount;
      item.baselineMatches=prevBaselineMatches
    }
    item.state=queuedHost&&requestPending?'uncertain':'failed';
    item.error=(e.message||'网络状态不确定')+(item.state==='uncertain'?'。请在 '+hostVerifyName(provider)+' 中核对原会话，避免重复发送':'');
    followup={status:'failed',error:item.error}
  }finally{
    if(sendingHintTimer&&typeof clearTimeout==='function')clearTimeout(sendingHintTimer);
    item.sendingVisible=false;
    item.uploadingPhotos=false;
    busy=false;
    if(typeof busySlow!=='undefined')busySlow=false;
    if(selected===id){renderConversation();showTask()}
  }
}
