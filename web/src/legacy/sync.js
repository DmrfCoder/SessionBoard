// Keeping the open conversation and its questions in step with the board.

// One conversation request at a time, so replies can never land out of order; a request made meanwhile runs right after.
let messagesInflightTarget=null;
let syncRetryTimer=null,syncRetryDelay=0;
const SYNC_RETRY_BASE_MS=2000,SYNC_RETRY_MAX_MS=15000;

function clearSyncRetry(){
  if(syncRetryTimer!==null){clearTimeout(syncRetryTimer);syncRetryTimer=null}
  syncRetryDelay=0
}

function scheduleSyncRetry(id,generation){
  if(syncRetryTimer!==null){clearTimeout(syncRetryTimer);syncRetryTimer=null}
  if(!syncFailed||selected!==id||generation!==selectionGeneration)return;
  if(typeof document!=='undefined'&&document.visibilityState==='hidden')return;
  const delay=syncRetryDelay?Math.min(SYNC_RETRY_MAX_MS,syncRetryDelay*2):SYNC_RETRY_BASE_MS;
  syncRetryDelay=delay;
  const myEpoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const timer=setTimeout(()=>{
    if(syncRetryTimer===timer)syncRetryTimer=null;
    if(!syncFailed||selected!==id||generation!==selectionGeneration)return;
    if(typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch))return;
    if(typeof document!=='undefined'&&document.visibilityState==='hidden')return;
    void refreshMessages()
  },delay);
  timer?.unref?.();
  syncRetryTimer=timer
}

function hasCurrentMessageRequest(task){
  return !!(foregroundMessagesBusy()&&messagesInflightTarget&&task?.content_stamp
    &&messagesInflightTarget.id===task.session_id&&messagesInflightTarget.stamp===task.content_stamp
    &&messagesInflightTarget.generation===selectionGeneration)
}

function maybeMarkSelectedRead(){
  pendingRead=false;
}

function refreshMessages(){if(messagesBusy){messagesAgain=true;return messagesBusy} // kept on one line: tests/test_conversation_scroll.cjs matches this text
  const myEpoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const job=(async()=>{
    try{
      do{
        messagesAgain=false;
        await loadMessages();
        if(typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch))break
      }while(messagesAgain&&selected)
    }finally{if(messagesBusy===job)messagesBusy=null}
  })();
  messagesBusy=job;
  return job
}

function pruneOptimisticForSelected(id){
  const optimistic=optimisticItems(id);
  let removed=false;
  for(let index=optimistic.length-1;index>=0;index--){
    const item=optimistic[index];
    const systemTrigger=item.system_trigger===true||String(item.requestId||'').startsWith('workflow_');
    if(item.state==='failed'&&!systemTrigger)continue;
    const exact=serverMessages.some(message=>(message.role==='user'||message.kind==='system_trigger')&&message.request_id&&message.request_id===item.requestId);
    const appears=exact||!systemTrigger&&(item.baselineMatches!==undefined?landedCount(item)>item.baselineMatches:
      serverMessages.slice(item.baselineCount).some(message=>message.role==='user'&&typeof message.text==='string'&&(item.text?(message.text===item.text||message.text.includes(item.text)):((item.photos?.length||item.images?.length||item.imageIds?.length)&&message.images?.length))));
    if(appears){
      if(typeof seedMatchedServerMessageImages==='function')seedMatchedServerMessageImages(item,serverMessages);
      for(const photo of item.photos||[])URL.revokeObjectURL(photo.url);
      optimistic.splice(index,1);
      removed=true
    }
  }
  return removed
}

function taskNeedsLiveMessageSync(task){
  return task.status==='running'||task.status==='launching'||task.team?.status==='running'
    ||task.status_pending||task.awaiting||task.needs_approval||Number(task.pending_approvals)>0||task.needs_input
    ||task.pending_outbox?.length||task.queued_messages?.length
    ||(typeof queuedMessages!=='undefined'&&queuedMessages?.length)
    ||(typeof optimisticItems==='function'&&optimisticItems(task.session_id).length>0)
    ||(typeof followup!=='undefined'&&(
      ['starting','running','needs_approval','waiting_relay','waiting_session'].includes(followup?.status)
      ||!!followup?.confirmation_pending
    ))
}

function selectedMessagesAreFresh(task){
  return !fullReload&&!syncFailed&&shownRevision>=0&&!!task?.content_stamp
    &&shownStamp===task.content_stamp&&!taskNeedsLiveMessageSync(task)
}

function finishCachedMessageSync(){
  clearSyncRetry();
  if(typeof messagesLoading!=='undefined')messagesLoading=false;
  if(typeof sessionInitialSyncPending!=='undefined')sessionInitialSyncPending=false;
  lastMessagesAt=Date.now();
  showSync()
}

function conversationMessagesPath(id,have,revision,stamp){
  let path='/api/sessions/'+id+'/messages';
  if(have>0){
    path+='?since='+have;
    if(revision>=0)path+='&rev='+encodeURIComponent(String(revision));
    if(stamp)path+='&stamp='+encodeURIComponent(String(stamp));
    path+='&pv=2';
  }
  return path
}

function messageCacheWaitMs(){
  return typeof Tatai!=='undefined'&&Tatai.net?.isRelay?500:150
}

async function waitForMessageSource(promise,signal,timeout){
  let stop,timer;
  const interrupted=new Promise(resolve=>{
    stop=()=>resolve(null);
    if(signal?.aborted)stop();
    else signal?.addEventListener('abort',stop,{once:true});
    if(timeout)timer=setTimeout(stop,timeout);
  });
  try{return await Promise.race([promise,interrupted])}catch(e){return null}
  finally{
    clearTimeout(timer);
    signal?.removeEventListener('abort',stop)
  }
}

async function loadMessages(){
  const id=selected,generation=selectionGeneration;
  if(!id)return;
  const reloading=fullReload;
  const epoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const currentTask=()=>Array.isArray(tasks)?tasks.find(t=>t.session_id===id):null;
  const controller=new AbortController();
  const target={id,stamp:currentTask()?.content_stamp,generation};
  messagesInflightTarget=target;
  messagesAbort=controller;
  try{
    const inflight=!fullReload&&findInflightPrefetch(id,target.stamp);
    const previous=inflightPrefetches.get(prefetchSessionKey(id));
    if(previous&&previous!==inflight)cancelMessagePrefetch(previous);
    let prefetched=null;
    if(inflight){
      inflight.foreground=true;
      if(typeof messagesLoading!=='undefined')messagesLoading=true;
      if(currentTask()?.unread)showSync();
      else Promise.resolve().then(()=>{
        if(!controller.signal.aborted&&selected===id&&generation===selectionGeneration)showSync()
      });
      prefetched=waitForMessageSource(inflight.promise,controller.signal);
    }
    if(!fullReload&&serverMessages.length===0&&typeof pendingCacheLoad!=='undefined'&&pendingCacheLoad?.id===id&&pendingCacheLoad.generation===generation){
      const openingSource=prefetched?Promise.race([pendingCacheLoad.promise,prefetched]):pendingCacheLoad.promise;
      await waitForMessageSource(openingSource,controller.signal,messageCacheWaitMs());
      if(controller.signal.aborted||selected!==id||generation!==selectionGeneration)return;
    }
    if(selectedMessagesAreFresh(currentTask())){
      finishCachedMessageSync();
      return
    }
    let data=null,refreshAfterPrefetch=false;
    if(prefetched){
      const result=await prefetched;
      if(controller.signal.aborted||selected!==id||generation!==selectionGeneration)return;
      if(selectedMessagesAreFresh(currentTask())){finishCachedMessageSync();return}
      const latestStamp=currentTask()?.content_stamp;
      // Stamps are opaque. The response must match the list or advance the
      // displayed snapshot, and only this adopted read can schedule a catch-up.
      if(result?.stamp&&(result.stamp===latestStamp||result.stamp!==shownStamp)){
        data=result;
        refreshAfterPrefetch=!!latestStamp&&result.stamp!==latestStamp;
      }else cancelMessagePrefetch(inflight);
    }
    if(!data){
      const have=fullReload?0:serverMessages.length;
      fullReload=false;
      target.stamp=currentTask()?.content_stamp;
      if(typeof messagesLoading!=='undefined')messagesLoading=true;
      showSync();
      const timeoutMs=(typeof boardBase!=='undefined'&&boardBase)||isRemoteBoardTransport()?25000:15000;
      data=await fetchBoardJson(conversationMessagesPath(id,have,shownRevision,shownStamp),{signal:controller.signal,priority:'high'},timeoutMs);
    }
    if(controller.signal.aborted||(typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(epoch)))return;
    if(selected!==id||generation!==selectionGeneration)return;const merged=mergeMessages(serverMessages,data); // kept on one line: tests/test_conversation_scroll.cjs matches this text
    syncFailed=false;
    clearSyncRetry();
    if(typeof messagesLoading!=='undefined')messagesLoading=false;
    if(typeof sessionInitialSyncPending!=='undefined')sessionInitialSyncPending=false;
    lastMessagesAt=Date.now();
    if(merged===null){
      if(reloading)throw Error('Invalid full conversation response');
      fullReload=true;
      messagesAgain=true;
      return
    }
    if(refreshAfterPrefetch)messagesAgain=true;
    if(typeof cancelConversationLoading==='function')cancelConversationLoading();
    let outboxChanged=false;
    let metricsChanged=false;
    let queuedChanged=false;
    let followupRunChanged=false;
    if('followup' in data){
      const prevRun=['starting','running'].includes(followup?.status);
      followup=data.followup||null;
      const nextRun=['starting','running'].includes(followup?.status);
      if(prevRun!==nextRun)followupRunChanged=true;
    }
    if('queued_messages' in data&&typeof queuedMessages!=='undefined'){
      const nextQueued=Array.isArray(data.queued_messages)?data.queued_messages:[];
      if(JSON.stringify(queuedMessages)!==JSON.stringify(nextQueued))queuedChanged=true;
      queuedMessages=nextQueued
    }
    if('current_turn_metrics' in data&&typeof currentTurnMetrics!=='undefined'){
      const nextMetrics=data.current_turn_metrics||null;
      if(JSON.stringify(currentTurnMetrics)!==JSON.stringify(nextMetrics))metricsChanged=true;
      currentTurnMetrics=nextMetrics
    }
    if(Array.isArray(data.outbox)&&typeof reconcileOutbox==='function'){outboxChanged=reconcileOutbox(id,data.outbox,{knownMessages:merged})}
    const stampChanged=data.stamp!==undefined&&data.stamp!==shownStamp;
    if(data.stamp!==undefined)shownStamp=data.stamp;
    try{
      if(data?.goal_ledger&&typeof updateSessionGoalLedger==='function'){
        const task=currentTask();
        if(task&&updateSessionGoalLedger(task,data.goal_ledger)&&typeof renderTeamAcceptanceBar==='function'){
          renderTeamAcceptanceBar(task)
        }
      }
      if(data.unchanged===true||(merged===serverMessages&&data.revision===shownRevision&&!stampChanged)){
        const revisionChanged=data.revision!==shownRevision;
        shownRevision=data.revision;
        const pruned=pruneOptimisticForSelected(id);
        if(stampChanged||revisionChanged)messageCache.save(id,serverMessages,shownRevision,shownStamp,{source:'user'});
        showSync();
        if(outboxChanged||pruned||metricsChanged||followupRunChanged||queuedChanged)renderConversation();
        if(('followup' in data||metricsChanged||queuedChanged)&&typeof showTask==='function')showTask();
        return
      }
      shownRevision=data.revision;
      serverMessages=merged;
      messageCache.save(id,serverMessages,data.revision,shownStamp,{source:'user'});
      if(typeof applyDraftPhotoBlobsForSession==='function')applyDraftPhotoBlobsForSession(id,serverMessages);
      if(typeof applyRecentSessionPhotoBlobs==='function')applyRecentSessionPhotoBlobs(id,serverMessages);
      pruneOptimisticForSelected(id);
      showSync();
      renderConversation();
      if(typeof showTask==='function')showTask()
    }catch(renderErr){
      if(typeof console!=='undefined'&&typeof console.error==='function')console.error('render after message sync failed:',renderErr);
      showSync();
    }
  }catch(e){
    if(controller.signal.aborted||selected!==id||generation!==selectionGeneration)return;
    if(typeof cancelConversationLoading==='function')cancelConversationLoading();
    if(typeof messagesLoading!=='undefined')messagesLoading=false;
    if(typeof sessionInitialSyncPending!=='undefined')sessionInitialSyncPending=false;
    syncFailed=true;
    showSync();
    scheduleSyncRetry(id,generation);
    if(shownRevision<0&&!optimisticItems(id).length)messages.replaceChildren(empty('暂时无法读取对话。'))
  }finally{
    if(messagesInflightTarget===target)messagesInflightTarget=null;
    if(messagesAbort===controller)messagesAbort=null;
    if(selected===id&&generation===selectionGeneration&&typeof messagesLoading!=='undefined'&&messagesLoading){
      messagesLoading=false;
      showSync()
    }
  }
}

function syncText(){
  if(!selected||draft)return'';
  if(syncFailed)return'同步失败，正在重试…';
  const loadingNow=typeof messagesLoading!=='undefined'&&!!messagesLoading;
  const initialPending=typeof sessionInitialSyncPending!=='undefined'&&!!sessionInitialSyncPending;
  const task=tasks.find(x=>x.session_id===selected);
  const stale=!!(task?.content_stamp&&task.content_stamp!==shownStamp);
  if((initialPending&&stale)||(loadingNow&&(initialPending||stale||shownRevision<0)))return'正在加载最新消息…';
  if(initialPending)return'';
  if(!stale){staleSince=0;return''}
  if(!staleSince){staleSince=Date.now();setTimeout(showSync,450)}
  return Date.now()-staleSince>400?'正在同步最新内容…':''
}

function showSync(){
  const el=$('sync-state');
  if(!el)return;
  const text=syncText(),hidden=!text;
  const composer=$('composer-area');
  if(!hidden&&composer?.contains?.(el)){
    // Keep the status visible when mobile collapses the entire composer.
    composer.before(el);
    el.style.alignSelf='center'
  }
  const textChanged=el.textContent!==text,visibilityChanged=el.hidden!==hidden;
  if(textChanged)el.textContent=text;
  if(visibilityChanged)el.hidden=hidden;
  el.classList.toggle('error',syncFailed&&!!text);
  el.classList.toggle('loading',!syncFailed&&!!text);
  if((textChanged||visibilityChanged)&&typeof conversationScroller!=='undefined')conversationScroller?.keepBottomIfNear?.()
}

const inflightPrefetches=new Map();
const completedPrefetchQueues=new Map();
const CONVERSATION_PREFETCH_LIMIT=32;
const RECENT_HISTORY_PREFETCH_LIMIT=24;
const REMOTE_PREFETCH_LIMIT=4;
const REMOTE_OTHER_PREFETCH_LIMIT=2;
const REMOTE_PREFETCH_CONCURRENCY=1;
const REMOTE_RUNNING_PREFETCH_COOLDOWN_MS=9000;
const remoteRunningPrefetchedAt=new Map();
const LOCAL_PREFETCH_CONCURRENCY=3;
let prefetchEpoch=null,prefetchAgain=false;

function isRemoteBoardTransport(){
  return typeof Tatai!=='undefined'&&Boolean(Tatai.net?.isRelay||Tatai.computers?.isActiveRemote?.())
}

function foregroundMessagesBusy(){
  return typeof messagesBusy==='undefined'?null:messagesBusy
}

function prefetchComputerEpoch(){
  return typeof currentComputerEpoch==='function'?currentComputerEpoch():''
}

function prefetchSessionKey(id){
  return activeConversationCacheScope()+id
}

function pendingCompletedPrefetches(){
  const scope=activeConversationCacheScope();
  if(!completedPrefetchQueues.has(scope))completedPrefetchQueues.set(scope,new Set());
  return completedPrefetchQueues.get(scope)
}

function findInflightPrefetch(id,stamp){
  const entry=inflightPrefetches.get(prefetchSessionKey(id));
  return entry?.stamp===stamp&&entry?.epoch===prefetchComputerEpoch()?entry:null
}

function cancelMessagePrefetch(entry){
  if(inflightPrefetches.get(entry.key)!==entry)return;
  inflightPrefetches.delete(entry.key);
  entry.controller?.abort()
}

function cancelOtherMessagePrefetches(id,{intentOnly=false,keepStamp}={}){
  const keep=prefetchSessionKey(id),epoch=prefetchComputerEpoch();
  for(const entry of inflightPrefetches.values()){
    if(entry.key===keep&&entry.epoch===epoch){
      if(keepStamp!==undefined&&entry.stamp!==keepStamp)cancelMessagePrefetch(entry);
      continue
    }
    if(!intentOnly||(entry.intent&&!entry.foreground))cancelMessagePrefetch(entry)
  }
}

function canPrefetchRemoteDelta(task,cached){
  return !!messageCache.openedAt?.(task.session_id)&&cached?.revision>=0
    &&!!cached.messages?.length&&cached.stamp!==task.content_stamp
}

function prefetchSession(task,{scheduled=false,incrementalOnly=false,canRequest=()=>true,
  claimRequest=()=>true,intent=false}={}){
  const id=task.session_id,stamp=task.content_stamp;
  const key=prefetchSessionKey(id),epoch=prefetchComputerEpoch();
  const completed=pendingCompletedPrefetches();
  const inflight=findInflightPrefetch(id,stamp);
  if(inflight){
    if(intent)inflight.intent=true;
    return inflight.promise
  }
  const previous=inflightPrefetches.get(key);
  if(previous){
    cancelMessagePrefetch(previous)
  }
  const source=isActiveConversation(task)?'active':'prefetch';
  const peeked=messageCache.peek(id);
  if(hasFreshPrefetch(task,peeked)){
    messageCache.setSource?.(id,source);
    completed.delete(id);
    return
  }
  const prefetchScope=scheduled&&source==='prefetch'&&!messageCache.openedAt?.(id)?activeConversationCacheScope():undefined;
  const releaseSlot=prefetchScope!==undefined&&!peeked?messageCache.reservePrefetchSlot?.(prefetchScope):undefined;
  if(releaseSlot===null)return;
  const controller=typeof AbortController==='function'?new AbortController():null;
  const entry={key,epoch,stamp,controller,intent,foreground:false,promise:null};
  inflightPrefetches.set(key,entry);
  const signal=controller?.signal;
  const isCurrent=()=>!signal?.aborted&&epoch===prefetchComputerEpoch()&&key===prefetchSessionKey(id)&&inflightPrefetches.get(key)===entry;
  const userInitiated=()=>entry.foreground||entry.intent;
  const canFetch=()=>isCurrent()&&(userInitiated()||canRequest());
  const fetchMessages=path=>{
    if(!canFetch()||(!userInitiated()&&!claimRequest()))return null;
    return waitForMessageSource(fetchBoardJson(path,{
      signal,priority:userInitiated()?'high':undefined,
    }),signal)
  };
  entry.promise=(async()=>{
    try{
      const loaded=peeked?{cached:messageCache.setSource?.(id,source)||peeked}
        :await waitForMessageSource(Promise.resolve(messageCache.load(id,{source,prefetchScope})).then(cached=>({cached})),
          signal,messageCacheWaitMs());
      if(!isCurrent())return null;
      // An overdue disk read is not a confirmed cache miss on a remote board.
      if(!loaded&&scheduled&&isRemoteBoardTransport()&&!userInitiated())return null;
      const cached=loaded?.cached;
      if(hasFreshPrefetch(task,cached)){
        if(tasks.find(t=>t.session_id===id)?.content_stamp===stamp)completed.delete(id);
        return null
      }
      const old=cached?.messages||[];
      const mustUseDelta=()=>incrementalOnly&&!userInitiated();
      if(mustUseDelta()&&(!old.length||!(cached?.revision>=0)))return null;
      let data=await fetchMessages(conversationMessagesPath(id,old.length,cached?.revision,cached?.stamp));
      if(!data||!isCurrent())return null;
      let merged=mergeMessages(old,data);
      if(merged===null&&old.length){
        if(mustUseDelta())return null;
        data=await fetchMessages(conversationMessagesPath(id,0));
        if(!data||!isCurrent())return null;
        merged=mergeMessages([],data)
      }
      if(merged===null)return null;
      const current=tasks.find(t=>t.session_id===id);
      if(id!==selected&&current?.content_stamp===stamp&&data.stamp===stamp&&!current.board_archived){
        const latest=messageCache.peek(id);
        if(!latest||latest===cached||latest.stamp!==stamp){
          messageCache.save(id,merged,data.revision,data.stamp??null,{source:isActiveConversation(current)?'active':'prefetch',prefetchScope});
          if(Array.isArray(data.outbox)&&typeof reconcileOutbox==='function')reconcileOutbox(id,data.outbox,{knownMessages:merged})
        }
        if(hasFreshPrefetch(current,messageCache.peek(id)))completed.delete(id);
      }
      return {...data,unchanged:false,start:undefined,messages:merged}
    }catch(e){return null}
    finally{
      releaseSlot?.();
      if(inflightPrefetches.get(key)===entry)inflightPrefetches.delete(key)
    }
  })();
  return entry.promise
}

function prefetchSessionIntent(id){
  if(typeof isShareGuest==='function'&&isShareGuest())return;
  if(id===selected||document.visibilityState==='hidden')return;
  const task=tasks.find(t=>t.session_id===id);
  if(task?.content_stamp){
    cancelOtherMessagePrefetches(id,{intentOnly:true,keepStamp:task.content_stamp});
    return prefetchSession(task,{intent:true})
  }
}

function prefetchActivity(task){
  return Number(task.last_activity_at||task.updated_at||0)
}

function isPriorityCompletedPrefetch(task,completed=pendingCompletedPrefetches()){
  return task.status==='completed'&&(task.unread||completed.has(task.session_id)||prefetchActivity(task)>Date.now()/1000-120)
}

function hasFreshPrefetch(task,cached){
  return !!(cached&&cached.stamp===task.content_stamp&&cached.revision>=0)
}

function prefetchPriority(task,completed=pendingCompletedPrefetches(),scope=activeConversationCacheScope()){
  if(task.unread||isPriorityCompletedPrefetch(task,completed))return 0;
  if(messageCache.openedAt?.(task.session_id,scope)||isActiveConversation(task))return 1;
  return 2
}

function removeCompletedPrefetch(id){pendingCompletedPrefetches().delete(id)}

async function prefetchConversations(completedIds=[]){
  if(typeof isShareGuest==='function'&&isShareGuest())return;
  const epoch=prefetchComputerEpoch();
  if(prefetchEpoch!==epoch){
    prefetchEpoch=epoch;
    prefetching=false;
  }
  const completed=pendingCompletedPrefetches();
  for(const id of completedIds)completed.add(id);
  if(document.visibilityState==='hidden')return;
  if(prefetching){prefetchAgain=true;return}
  prefetching=true;
  try{
    const canContinue=()=>epoch===prefetchComputerEpoch()&&document.visibilityState!=='hidden';
    const canRequest=()=>canContinue()&&!foregroundMessagesBusy();
    const remote=isRemoteBoardTransport();
    const cutoff=Date.now()-REMOTE_RUNNING_PREFETCH_COOLDOWN_MS;
    for(const [key,at] of remoteRunningPrefetchedAt)if(at<=cutoff)remoteRunningPrefetchedAt.delete(key);
    const running=task=>task.status==='running'||task.status==='launching'||task.team?.status==='running';
    const concurrency=remote?REMOTE_PREFETCH_CONCURRENCY:LOCAL_PREFETCH_CONCURRENCY;
    let remaining=remote?REMOTE_PREFETCH_LIMIT:CONVERSATION_PREFETCH_LIMIT;
    let remoteOther=REMOTE_OTHER_PREFETCH_LIMIT;
    do{
      prefetchAgain=false;
      await messageCache.syncSources?.(tasks);
      // Desktop auto-selection starts its message request synchronously, without returning it.
      while(canContinue()&&foregroundMessagesBusy())await foregroundMessagesBusy();
      if(!canContinue())break;
      if(prefetchAgain)continue;
      const byPriority=[[],[],[]];
      const available=new Set();
      for(const task of tasks){
        if(!task?.session_id||task.session_id===selected||task.board_archived)continue;
        available.add(task.session_id);
        if(!task.content_stamp)continue;
        const cached=messageCache.peek?.(task.session_id);
        if(hasFreshPrefetch(task,cached))completed.delete(task.session_id);
        const priority=prefetchPriority(task,completed);
        if(remote&&priority!==0&&!canPrefetchRemoteDelta(task,cached))continue;
        if(remote&&priority===1&&running(task)&&cached&&
          remoteRunningPrefetchedAt.has(prefetchSessionKey(task.session_id)))continue;
        if(priority!==2||task.status==='completed')byPriority[priority].push(task);
      }
      for(const id of completed)if(!available.has(id))completed.delete(id);
      const priorityActivity=task=>Math.max(messageCache.openedAt?.(task.session_id)||0,prefetchActivity(task)*1000);
      byPriority[0].sort((a,b)=>Number(completed.has(b.session_id))-Number(completed.has(a.session_id))
        ||prefetchActivity(b)-prefetchActivity(a));
      byPriority[1].sort((a,b)=>priorityActivity(b)-priorityActivity(a));
      const recentOrder=typeof promptTime==='function'?promptTime:prefetchActivity;
      byPriority[2].sort((a,b)=>recentOrder(b)-recentOrder(a)||a.session_id.localeCompare(b.session_id));
      for(const [priority,group] of byPriority.entries()){
        if(!remaining||!canRequest())break;
        const canStart=()=>remaining>0&&(!remote||priority===0||remoteOther>0)&&canRequest();
        const claimRequest=()=>{
          if(!canStart())return false;
          remaining--;
          if(remote&&priority!==0)remoteOther--;
          return true
        };
        let batch=group;
        if(priority===2){
          const ordinarySlots=messageCache.prefetchSlots?.(activeConversationCacheScope())??RECENT_HISTORY_PREFETCH_LIMIT;
          const completedSlots=byPriority[0].filter(task=>!messageCache.openedAt?.(task.session_id)&&!isActiveConversation(task)).length;
          batch=group.slice(0,Math.min(RECENT_HISTORY_PREFETCH_LIMIT,Math.max(0,ordinarySlots-completedSlots)));
        }
        let next=0;
        async function worker(){
          while(next<batch.length&&canStart()&&!prefetchAgain){
            const candidate=batch[next++];
            const task=tasks.find(t=>t.session_id===candidate.session_id);
            if(task?.content_stamp===candidate.content_stamp&&task.session_id!==selected&&!task.board_archived
              &&!hasFreshPrefetch(task,messageCache.peek?.(task.session_id))){
              const key=prefetchSessionKey(task.session_id);
              const result=await prefetchSession(task,{
                scheduled:true,incrementalOnly:remote&&(priority!==0||!task.unread),canRequest,claimRequest,
              });
              if(result&&remote&&running(task)&&canContinue()&&task.session_id!==selected){
                remoteRunningPrefetchedAt.set(key,Date.now())
              }
            }
          }
        }
        await Promise.all(Array.from({length:Math.min(concurrency,batch.length)},worker));
      }
    }while(remaining>0&&canRequest()&&prefetchAgain)
  }catch(e){}finally{if(prefetchEpoch===epoch)prefetching=false}
}

var questionLoading=false;
let questionRequestSeq=0,questionInFlightCount=0;
// Only the newest read can update the panel. Older reads still count until they settle.
let questionLoadingSessionId=null,questionLoadingEpoch=null,questionLoadingPromise=null;

function refreshQuestions(opts={}){
  const id=selected,myEpoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  if(!id)return;
  if(opts?.force!==true&&questionLoadingPromise&&questionLoadingSessionId===id&&questionLoadingEpoch===myEpoch)return questionLoadingPromise;
  const reqSeq=++questionRequestSeq;
  const isCurrent=()=>reqSeq===questionRequestSeq&&selected===id&&
    (typeof isCurrentComputerEpoch!=='function'||isCurrentComputerEpoch(myEpoch));
  questionLoadingSessionId=id;
  questionLoadingEpoch=myEpoch;
  questionInFlightCount++;
  questionLoading=true;
  const load=(async()=>{
    try{
      const data=await fetchBoardJson('/api/sessions/'+id+'/questions');
      if(!isCurrent())return;
      questionConnected=!!data.connected;
      if(data.connected){
        const pending=Array.isArray(data.pending)?data.pending:[];
        questionGroups=pending.filter(g=>g&&!(typeof isQuestionAnsweredLocally==='function'&&isQuestionAnsweredLocally(id,g.id)));
        $('question-notice').textContent=''
      }
      renderQuestions();
      if(!data.connected&&questionGroups.length)$('question-notice').textContent='问题连接暂不可用，已保留填写内容；连接恢复后可提交'
    }catch(e){
      if(isCurrent()&&questionGroups.length){
        questionConnected=false;
        renderQuestions();
        $('question-notice').textContent='问题连接暂不可用，已保留填写内容'
      }
    }
  })();
  questionLoadingPromise=load.finally(()=>{
    questionInFlightCount--;
    questionLoading=questionInFlightCount>0;
    if(reqSeq===questionRequestSeq){
      questionLoadingSessionId=null;
      questionLoadingEpoch=null;
      questionLoadingPromise=null
    }
  });
  return questionLoadingPromise
}
