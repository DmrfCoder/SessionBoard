// Follow-up state of the open session and sending a follow-up.

const followupSubmissions=new Map();
let followupFetch=null;

function followupSubmissionKey(id){
  return JSON.stringify([typeof activeComputerScope==='function'?activeComputerScope():'',id])
}

function isFollowupSubmitting(id=selected){
  return followupSubmissions.has(followupSubmissionKey(id))
}

function followupSendingLabel(id){
  return followupSubmissions.get(followupSubmissionKey(id))?.sendingVisible
}

function abortFollowupFetch(){
  followupFetch?.controller.abort();
  followupFetch=null
}

function refreshFollowup({force=false}={}){
  const id=selected,epoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const generation=typeof selectionGeneration==='number'?selectionGeneration:0;
  if(!id){abortFollowupFetch();return}
  const key=JSON.stringify([id,epoch,generation]);
  if(!force&&followupFetch?.key===key)return followupFetch.promise;
  abortFollowupFetch();
  const job={key,controller:new AbortController()};
  followupFetch=job;
  job.promise=readFollowup(job,id,epoch,generation);
  return job.promise
}

async function readFollowup(job,id,epoch,generation){
  try{
    const data=await fetchBoardJson('/api/sessions/'+id+'/followup',{signal:job.controller.signal});
    if(followupFetch!==job||selected!==id||
      (typeof selectionGeneration==='number'&&selectionGeneration!==generation)||
      (typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(epoch)))return;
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
  finally{if(followupFetch===job)followupFetch=null}
}

function outboxMessageTimeSec(value){
  const numeric=typeof value==='string'&&value.trim()?Number(value):value;
  if(typeof numeric==='number'&&Number.isFinite(numeric))return numeric>=1e11?numeric/1000:numeric;
  if(typeof value==='string'&&value.trim()&&!Number.isFinite(numeric))return Date.parse(value)/1000;
  return NaN
}

const protectedDiagnosticKinds=new Set(['checkpoint','design_confirm','l4_archive_blocked','probe_wait_start','probe_wait_done',
  'stage_duration_notice','async_review_alert','stage_budget_bypassed','error','mode_divider','gate','user_confirmation','system_trigger']);

function isTeamOrchestrationDiagnostic(item){
  const meta=item?.team_meta;
  const kind=meta?.kind||item?.kind;
  if(protectedDiagnosticKinds.has(kind)||protectedDiagnosticKinds.has(item?.kind)||protectedDiagnosticKinds.has(meta?.event))return false;
  return item?.role!=='user'&&(
    ['hook_policy_diagnostic','readonly_host_failover'].includes(meta?.event)||
    ['aiden_model_fallback','aiden_gemini_fallback','aiden_codex_preflight_fallback','quota_fallback'].includes(kind));
}

function acceptedOutboxWasSuperseded(id,item,messages){
  if(!Array.isArray(messages)||!messages.length)return false;
  const baseline=Number.isInteger(item.baselineCount)?item.baselineCount:0;
  const supersessionEvidence=message=>message&&!isTeamOrchestrationDiagnostic(message)&&
    message.team_meta?.checkpoint_kind!=='service_restart'&&message.checkpoint_kind!=='service_restart';
  if(id===selected&&typeof followup!=='undefined'&&followup?.status==='completed'&&
    followup.client_request_id===item.requestId&&messages.slice(Math.max(0,baseline-(id===selected&&typeof serverMessages!=='undefined'&&messages===serverMessages&&typeof serverWindowStart==='number'?serverWindowStart:0))).some(supersessionEvidence))return true;
  const itemSec=outboxMessageTimeSec(item.createdAt);
  return itemSec>=1e9&&messages.some(message=>{
    if(!supersessionEvidence(message))return false;
    const kind=message.team_meta?.kind||message.kind;
    const finalAnswer=message.role==='assistant'&&!message.is_intermediate&&!message.team_meta?.is_intermediate&&
      !String(kind||'').startsWith('probe_wait_')&&!String(message.kind||'').startsWith('probe_wait_')&&
      (message.phase==='final_answer'||message.kind==='final_answer'||(!message.phase&&!message.kind));
    return (message.role==='user'||finalAnswer)&&outboxMessageTimeSec(message.timestamp)>itemSec+1
  })
}

function reconcileOutbox(id,outbox,{onlyRequestId=null,knownMessages=selected===id&&typeof serverMessages!=='undefined'
  ?serverMessages:(typeof messageCache!=='undefined'?messageCache?.peek?.(id)?.messages:null)}={}){
  const list=optimisticItems(id);
  const snap=items=>JSON.stringify(items.map(x=>[x.requestId,x.text,x.imageIds,x.images,x.quote,x.model,x.effort,x.state,x.stopped,x.error,x.baselineCount,x.baselineMatches,x.createdAt,x.updatedAt,x.movedTo,x.referenced_sessions,x.system_trigger,x.triggerKind]));
  const before=snap(list);
  const byId=new Map(list.map(x=>[x.requestId,x]));
  const retryingIds=new Set(list.filter(x=>x.state==='sending'&&x.retryOf).map(x=>x.retryOf));
  const serverIds=new Set(),next=[];
  for(const row of outbox){
    if(!row||!row.requestId||(onlyRequestId&&row.requestId!==onlyRequestId)||retryingIds.has(row.requestId)||
      (typeof isOutboxDismissed==='function'&&isOutboxDismissed(id,row.requestId)))continue;
    const action=typeof queuedActionFor==='function'?queuedActionFor(id,row.requestId):null;
    if(action?.kind==='delete')continue;
    const text=action?.kind==='edit'&&action.until>0&&row.state==='queued'?action.text:row.text;
    // An older outbox response may arrive after the corresponding transcript.
    const systemTrigger=row.system_trigger===true||String(row.requestId).startsWith('workflow_');
    if(systemTrigger||['queued','sent','delivered'].includes(row.state)){
      const matched=Number.isInteger(row.baselineCount)||Number.isInteger(row.baselineMatches)
        ?itemAppearsInMessages(row,knownMessages)
        :knownMessages?.some(m=>(m.role==='user'||m.kind==='system_trigger')&&m.request_id===row.requestId);
      if(matched)continue
    }
    serverIds.add(row.requestId);
    const existing=byId.get(row.requestId);
    if(existing){
      if(row.system_trigger===true)existing.system_trigger=true;
      existing.triggerKind=row.triggerKind;
      if(existing.state!=='sending'){
        existing.text=text??existing.text??'';
        existing.imageIds=Array.isArray(row.imageIds)?row.imageIds.slice():(existing.imageIds||[]);
        existing.images=Array.isArray(row.images)?row.images:[];
        existing.quote=row.quote??null;
        if(Array.isArray(row.referenced_sessions))existing.referenced_sessions=row.referenced_sessions;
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
      next.push({sessionId:id,requestId:row.requestId,text:text||'',photos:[],imageIds:Array.isArray(row.imageIds)?row.imageIds.slice():[],images:Array.isArray(row.images)?row.images:[],quote:row.quote||null,model:row.model||'',effort:row.effort||'',state:row.state,stopped:!!row.stopped,error:row.error||'',baselineCount:Number.isInteger(row.baselineCount)?row.baselineCount:(typeof conversationTotalCount==='function'?conversationTotalCount():(typeof serverMessages!=='undefined'?serverMessages.length:0)),baselineMatches:Number.isInteger(row.baselineMatches)?row.baselineMatches:0,createdAt:Number.isFinite(row.createdAt)?row.createdAt:0,updatedAt:Number.isFinite(row.updatedAt)?row.updatedAt:0,fromServer:true,fromOutbox:true,retryFreshId:row.state==='failed',
        ...(row.system_trigger===true?{system_trigger:true}:{}),
        ...(row.triggerKind?{triggerKind:row.triggerKind}:{}),
        ...(Array.isArray(row.referenced_sessions)?{referenced_sessions:row.referenced_sessions}:{})})
    }
  }
  for(const item of list){
    if(serverIds.has(item.requestId))continue;
    if(onlyRequestId&&item.requestId!==onlyRequestId){
      next.push(item);
      continue
    }
    if(typeof queuedActionFor==='function'&&queuedActionFor(id,item.requestId)?.kind==='delete')continue;
    const activeAnswered=!!(item.answeredQuestion&&Array.isArray(tasks)&&tasks.find(t=>t.session_id===id)?.status==='running');
    // An immediate POST can be accepted into the outbox before the host starts it.
    const accepted=['sent','delivered'].includes(item.state)||(item.state==='queued'&&item.willQueue===false);
    const appeared=accepted&&itemAppearsInMessages(item,knownMessages);
    const systemTrigger=item.system_trigger===true||String(item.requestId||'').startsWith('workflow_');
    const superseded=accepted&&!appeared&&!systemTrigger&&(item.fromServer||item.fromOutbox)&&acceptedOutboxWasSuperseded(id,item,knownMessages);
    const keepLocal=!superseded&&(item.state==='sending'||item.state==='pending'||item.state==='uncertain'||(accepted&&!appeared)||(activeAnswered&&!appeared)||(item.state==='failed'&&!item.fromServer)||(item.state==='moved'&&followup?.status==='moved'&&followup?.client_request_id===item.requestId));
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
  if(msgs.some(m=>(m.role==='user'||m.kind==='system_trigger')&&m.request_id&&m.request_id===item.requestId))return true;
  if(item.system_trigger===true||String(item.requestId||'').startsWith('workflow_'))return false;
  const matches=m=>m.role==='user'&&typeof m.text==='string'&&(item.text?(m.text===item.text||m.text.includes(item.text)):((item.photos?.length||item.images?.length||item.imageIds?.length)&&m.images?.length));
  if(item.baselineMatches!==undefined)return msgs.filter(matches).length>item.baselineMatches;
  return msgs.slice(Math.max(0,(item.baselineCount||0)-(typeof serverMessages!=='undefined'&&msgs===serverMessages&&typeof serverWindowStart==='number'?serverWindowStart:0))).some(matches)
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
  const id=item.sessionId,task=tasks.find(task=>task.session_id===id),provider=task?.provider;
  const isGuest=typeof isShareGuest==='function'&&isShareGuest();
  if(isGuest&&(typeof shareGuestInfo!=='function'||shareGuestInfo()?.mode!=='chat'))return;
  const integrator=task?.is_repo_integrator===true,queuedHost=hookQueuedProvider(provider)&&!integrator;
  const key=followupSubmissionKey(id);
  const epoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const sameComputer=()=>typeof isCurrentComputerEpoch!=='function'||isCurrentComputerEpoch(epoch);
  const isVisible=()=>sameComputer()&&selected===id;
  if(busy||followupSubmissions.has(key)||item.state==='sending'||(queuedHost&&!['pending','failed'].includes(item.state)))return;
  if(selected!==id)return;
  const prevRequestId=item.requestId,prevCreatedAt=item.createdAt,prevBaselineCount=item.baselineCount,prevBaselineMatches=item.baselineMatches;
  let retried=false;
  if(item.retryFreshId){
    retried=true;
    if(!item.retryOf)item.retryOf=item.requestId;
    if(String(item.requestId||'').startsWith('workflow_'))item.system_trigger=true;
    item.requestId=typeof newRequestId==='function'?newRequestId():item.requestId+'_r';
    item.retryFreshId=false;
    item.createdAt=Date.now()/1000;
    if(typeof serverMessages!=='undefined'&&Array.isArray(serverMessages)){
      item.baselineCount=(typeof conversationTotalCount==='function'?conversationTotalCount():serverMessages.length);
      if(typeof landedCount==='function')item.baselineMatches=landedCount(item)
    }
  }
  interruptNotice='';
  followupSubmissions.set(key,item);
  item.state='sending';
  item.error='';
  const activeCompId=(typeof Tatai!=='undefined'&&typeof Tatai.computers?.activeId==='function')?(Tatai.computers.activeId()||''):'';
  const uploadTarget={targetKey:'session:'+id,compId:activeCompId,sessionId:id};
  const existingCount=item.imageIds?.length||0;
  const remainingPhotos=(item.photos||[]).slice(existingCount);
  const needsPhotoUpload=remainingPhotos.some(p=>!(p?.preUpload?.imageId&&p.preUpload.targetKey===uploadTarget.targetKey&&(p.preUpload.compId||'')===uploadTarget.compId));
  item.sendingVisible=needsPhotoUpload;
  item.uploadingPhotos=needsPhotoUpload;
  let sendingHintTimer=0;
  if(typeof setTimeout==='function'){
    sendingHintTimer=setTimeout(()=>{
      sendingHintTimer=0;
      if(item.state!=='sending')return;
      item.sendingVisible=true;
      if(isVisible()){renderConversation();showTask()}
    },380)
  }
  let requestPending=false,postedFollowup=false,clientRejected=false;
  if(retried&&typeof conversationScroller!=='undefined'&&conversationScroller?.latest)conversationScroller.latest();
  renderConversation();
  showTask();
  try{
    if(integrator&&(!item.text?.trim()||item.photos?.length||item.imageIds?.length))throw Error('主仓排查仅支持纯文本指令');
    if(!item.imageIds)item.imageIds=[];
    const upload=(photo,opts)=>{
      if(!sameComputer())throw Error('电脑已切换，请切回原电脑后重试');
      return Tatai.net.upload('/api/sessions/'+id+'/uploads',photo.file,photo.type,{...opts,onProgress:progress=>{
        opts?.onProgress?.(progress);
        if(photo.kind==='video'){
          item.uploadProgress='正在上传视频…'+(progress.total>0?' '+Math.min(100,Math.round(progress.loaded*100/progress.total))+'%':'');
          const now=Date.now();
          if(isVisible()&&now-(item._uploadProgressAt||0)>200){item._uploadProgressAt=now;renderConversation()}
        }
      }})
    };
    if(typeof uploadPhotosConcurrently==='function'){
      await uploadPhotosConcurrently(item.photos||[],item.imageIds,upload,4,uploadTarget)
    }else{
      for(let i=item.imageIds.length;i<(item.photos?.length||0);i++){
        const photo=item.photos[i];
        const uploaded=await upload(photo);
        const result=await readJson(uploaded);
        if(!uploaded.ok)throw Error(uploadProblem(uploaded.status,result));
        if((typeof seedLocalUploadedMedia==='function'||typeof seedLocalUploadedImage==='function')&&result.image_id){
          const url=(typeof result.url==='string'&&result.url.startsWith('/api/'))?result.url:(typeof sessionUploadImagePath==='function'?sessionUploadImagePath(id,result.image_id):'');
          if(typeof seedLocalUploadedMedia==='function')seedLocalUploadedMedia(url,photo.file);
          else seedLocalUploadedImage(url,photo.file)
        }
        item.imageIds.push(result.image_id)
      }
    }
    item.uploadingPhotos=false;
    if(!sameComputer())throw Error('电脑已切换，请切回原电脑后重试');
    if(item.sendingVisible&&isVisible())renderConversation();
    const body={input_origin:'board',prompt:item.text,image_ids:item.imageIds,client_request_id:item.requestId};
    if(!integrator&&!(typeof isShareGuest==='function'&&isShareGuest())&&item.referenced_sessions?.length){
      body.referenced_sessions=item.referenced_sessions.map(ref=>({session_id:ref.session_id}))
    }
    if(item.quote)body.quote=item.quote;
    if(provider!=='trae'){
      if(item.model)body.model=item.model;
      if(item.effort)body.effort=item.effort;
    }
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
    if(integrator&&response.status===202&&data.integrator_action){
      item.state='sent';
      if(sameComputer()){
        const items=optimisticItems(id);
        for(let index=items.length-1;index>=0;index--){
          if(items[index]===item||items[index].requestId===(item.retryOf||item.requestId))items.splice(index,1)
        }
      }
      if(isVisible()){
        abortFollowupFetch();
        followup=null;
        if(chosenModel===item.model)chosenModel='';
        if(chosenEffort===item.effort)chosenEffort='';
        settingsSignature='';
      }
      const refreshes=[];
      if(sameComputer()&&typeof refresh==='function')refreshes.push(refresh());
      if(isVisible()&&typeof refreshMessages==='function')refreshes.push(refreshMessages());
      await Promise.allSettled(refreshes);
      return
    }
    if(data.delivery_uncertain&&!queuedHost)throw Error('上次请求可能已送达，未再次发送。请核查任务消息后决定是否重新发起。');
    item.fromServer=!data.answered_question;
    item.fromOutbox=!data.answered_question;
    const retryOf=item.retryOf;
    item.retryOf='';
    if(sameComputer()&&retryOf&&retryOf!==item.requestId){
      const items=optimisticItems(id),idx=items.findIndex(row=>row!==item&&row.requestId===retryOf);
      if(idx>=0)items.splice(idx,1);
    }
    item.willQueue=!!data.queued;
    item.answeredQuestion=!!data.answered_question;
    const defaultStatus=data.queued?'waiting_session':'starting';
    const nextFollowup=('followup' in data)?(data.followup||null):{status:defaultStatus,client_request_id:item.requestId};
    if(isVisible()){
      abortFollowupFetch();
      followup=nextFollowup;
      if(typeof queuedMessages!=='undefined'){
        const newEntry=(data.queued_messages||nextFollowup?.queued_messages)?.find(row=>row.request_id===item.requestId);
        if(newEntry&&!queuedMessages.some(row=>row.request_id===item.requestId))queuedMessages.push(newEntry);
      }
    }
    if(data.answered_question){
      item.state='sent';
      item.error='';
      if(isVisible()&&typeof refreshQuestions==='function')refreshQuestions();
    }else if(queuedHost){
      if(data.delivery_uncertain){
        const uncertain={status:'failed',delivery_uncertain:true,client_request_id:item.requestId,error:'上次请求可能已送达，请在 '+hostVerifyName(provider)+' 中核对原会话，避免重复发送'};
        if(isVisible())followup=uncertain;
        updateClaudeDelivery(item,uncertain,provider)
      }else if(data.queued){
        item.state='queued';
        item.error=''
      }else{
        updateClaudeDelivery(item,nextFollowup||{status:defaultStatus,client_request_id:item.requestId},provider)
      }
    }else item.state=data.queued?'queued':'sent';
    if(isVisible()){
      if(chosenModel===item.model)chosenModel='';
      if(chosenEffort===item.effort)chosenEffort='';
      settingsSignature='';
    }
    if(sameComputer()&&Array.isArray(data.outbox)&&!data.delivery_uncertain){
      // Mutation responses may carry snapshots older than concurrent queue actions.
      reconcileOutbox(id,data.outbox,{onlyRequestId:item.requestId});
      if(typeof refresh==='function')void refresh()
    }else if(isVisible()){
      void refreshFollowup({force:true})
    }
    if(isVisible()&&typeof refreshMessages==='function')void refreshMessages()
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
    if(isVisible())followup={status:'failed',error:item.error};
    else if(globalThis.Tatai?.toast?.show)globalThis.Tatai?.toast?.show?.(item.error,'error');
    else if(typeof showListNotice==='function')showListNotice(item.error,'error')
  }finally{
    if(sendingHintTimer&&typeof clearTimeout==='function')clearTimeout(sendingHintTimer);
    item.sendingVisible=false;
    item.uploadingPhotos=false;
    followupSubmissions.delete(key);
    if(isVisible()){renderConversation();showTask()}
  }
}
