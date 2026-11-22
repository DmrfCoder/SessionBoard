// Follow-up state of the open session and sending a follow-up.

async function refreshFollowup(){
  const id=selected;
  if(!id)return;
  try{
    const data=await fetchBoardJson('/api/sessions/'+id+'/followup');
    if(selected!==id)return;
    followup=data.followup;
    const optimistic=optimisticItems(id),provider=selectedProvider();
    if(Array.isArray(data.outbox)){
      const changed=reconcileOutbox(id,data.outbox);
      const movedItem=followup?.status==='moved'?optimistic.find(item=>item.requestId===followup.client_request_id):null;
      if(movedItem&&movedItem.state!=='moved'){
        updateClaudeDelivery(movedItem,followup,provider);
        renderConversation()
      }else if(changed)renderConversation()
    }else{
      const matched=optimistic.find(item=>item.requestId===followup?.client_request_id);
      if(matched&&matched.state!=='uncertain'&&hookQueuedProvider(provider)){
        updateClaudeDelivery(matched,followup,provider);
        renderConversation()
      }else{
        if(matched&&matched.state==='sending'){
          matched.state=followup?.status==='failed'?'failed':'sent';
          renderConversation()
        }
        if(matched&&followup?.status==='failed')matched.error=followup.error||'提交失败'
      }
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
  for(const row of outbox){
    if(!row||!row.requestId||retryingIds.has(row.requestId))continue;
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
        if(row.state==='failed')existing.retryFreshId=true
      }
      next.push(existing)
    }else{
      next.push({sessionId:id,requestId:row.requestId,text:row.text||'',photos:[],imageIds:Array.isArray(row.imageIds)?row.imageIds.slice():[],images:Array.isArray(row.images)?row.images:[],quote:row.quote||null,model:row.model||'',effort:row.effort||'',state:row.state,stopped:!!row.stopped,error:row.error||'',baselineCount:Number.isInteger(row.baselineCount)?row.baselineCount:(typeof serverMessages!=='undefined'?serverMessages.length:0),baselineMatches:Number.isInteger(row.baselineMatches)?row.baselineMatches:0,createdAt:Number.isFinite(row.createdAt)?row.createdAt:0,updatedAt:Number.isFinite(row.updatedAt)?row.updatedAt:0,fromServer:true,retryFreshId:row.state==='failed'})
    }
  }
  for(const item of list){
    if(serverIds.has(item.requestId))continue;
    const keepLocal=item.state==='sending'||item.state==='pending'||item.state==='uncertain'||(item.state==='failed'&&!item.fromServer)||(item.state==='moved'&&followup?.status==='moved'&&followup?.client_request_id===item.requestId);
    if(keepLocal)next.push(item);else for(const photo of item.photos||[])if(typeof URL!=='undefined'&&URL.revokeObjectURL)URL.revokeObjectURL(photo.url)
  }
  next.sort((a,b)=>(a.createdAt||0)-(b.createdAt||0));
  list.splice(0,list.length,...next);
  return snap(list)!==before
}

async function sendFollowup(item){
  const id=item.sessionId,provider=tasks.find(task=>task.session_id===id)?.provider,queuedHost=hookQueuedProvider(provider);
  if(busy||item.state==='sending'||(queuedHost&&!['pending','failed'].includes(item.state)))return;
  if(selected!==id)return;
  const prevRequestId=item.requestId;
  if(item.retryFreshId){
    if(!item.retryOf)item.retryOf=item.requestId;
    item.requestId=typeof newRequestId==='function'?newRequestId():item.requestId+'_r';
    item.retryFreshId=false
  }
  interruptNotice='';
  busy=true;
  item.state='sending';
  item.error='';
  let requestPending=false,postedFollowup=false;
  renderConversation();
  showTask();
  try{
    if(!item.imageIds)item.imageIds=[];
    for(let i=item.imageIds.length;i<(item.photos?.length||0);i++){
      const photo=item.photos[i];
      const uploaded=await fetch('/api/sessions/'+id+'/uploads',{method:'POST',headers:{'Content-Type':photo.type},body:photo.file});
      const result=await readJson(uploaded);
      if(!uploaded.ok)throw Error(result.error||'图片上传失败');
      item.imageIds.push(result.image_id)
    }
    const body={prompt:item.text,image_ids:item.imageIds,client_request_id:item.requestId};
    if(item.quote)body.quote=item.quote;
    if(item.model)body.model=item.model;
    if(item.effort)body.effort=item.effort;
    if(item.retryOf)body.retry_of=item.retryOf;
    postedFollowup=true;
    requestPending=true;
    const response=await fetch('/api/sessions/'+id+'/followup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const data=await readJson(response);
    requestPending=false;
    if(!response.ok){
      if(typeof response.status==='number'&&response.status<500&&prevRequestId!==item.requestId){
        item.requestId=prevRequestId;
        item.retryOf='';
        item.retryFreshId=true
      }
      throw Error(data.error||'提交失败')
    }
    if(data.delivery_uncertain&&!queuedHost)throw Error('上次请求可能已送达，未再次发送。请核查任务消息后决定是否重新发起。');
    item.fromServer=true;
    item.retryOf='';
    const defaultStatus=data.queued?'waiting_session':'starting';
    followup=data.followup||{status:defaultStatus,client_request_id:item.requestId};
    if(queuedHost){
      if(data.delivery_uncertain)followup={status:'failed',delivery_uncertain:true,client_request_id:item.requestId,error:'上次请求可能已送达，请在 '+hostVerifyName(provider)+' 中核对原会话，避免重复发送'};
      updateClaudeDelivery(item,followup,provider)
    }else item.state=data.queued?'queued':'sent';
    chosenModel='';
    chosenEffort='';
    settingsSignature='';
    await refreshFollowup()
  }catch(e){
    if(!postedFollowup&&prevRequestId!==item.requestId){
      item.requestId=prevRequestId;
      item.retryOf='';
      item.retryFreshId=true
    }
    item.state=queuedHost&&requestPending?'uncertain':'failed';
    item.error=(e.message||'网络状态不确定')+(item.state==='uncertain'?'。请在 '+hostVerifyName(provider)+' 中核对原会话，避免重复发送':'');
    followup={status:'failed',error:item.error}
  }finally{
    busy=false;
    if(selected===id){renderConversation();showTask()}
  }
}
