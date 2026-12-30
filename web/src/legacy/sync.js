// Keeping the open conversation and its questions in step with the board.

// One conversation request at a time, so replies can never land out of order; a request made meanwhile runs right after.
let messagesInflightTarget=null;
let recentRemoteMessageRead=null;
let staleStampRetryState=null;
function scheduleStaleStampRetry(id,stamp,epoch,generation){
  const previous=staleStampRetryState;
  if(!previous||previous.id!==id||previous.stamp!==stamp||previous.epoch!==epoch||previous.generation!==generation){
    if(previous?.timer)clearTimeout(previous.timer);
    staleStampRetryState={id,stamp,epoch,generation,count:0,timer:null};
  }
  const state=staleStampRetryState;
  if(state.timer!==null||state.count>=2)return;
  state.count++;
  state.timer=setTimeout(()=>{
    state.timer=null;
    if(staleStampRetryState!==state||selected!==id||selectionGeneration!==generation||prefetchComputerEpoch()!==epoch)return;
    if(tasks.find(task=>task.session_id===id)?.content_stamp!==stamp||shownStamp===stamp)return;
    void refreshMessages();
  },500);
  state.timer?.unref?.();
}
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
      serverMessages.slice(Math.max(0,item.baselineCount-(typeof serverWindowStart==='number'?serverWindowStart:0))).some(message=>message.role==='user'&&typeof message.text==='string'&&(item.text?(message.text===item.text||message.text.includes(item.text)):((item.photos?.length||item.images?.length||item.imageIds?.length)&&message.images?.length))));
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
  if(typeof tasksHydratedFromCache==='boolean'&&tasksHydratedFromCache)return false;
  return !fullReload&&!syncFailed&&shownRevision>=0&&!!task?.content_stamp
    &&shownStamp===task.content_stamp&&!taskNeedsLiveMessageSync(task)
}

function finishCachedMessageSync(){
  clearSyncRetry();
  if(typeof messagesLoading!=='undefined')messagesLoading=false;
  if(typeof sessionInitialSyncPending!=='undefined')sessionInitialSyncPending=false;
  lastMessagesAt=Date.now();
  showSync();
  if(typeof syncSelectedViewedState==='function')syncSelectedViewedState()
}

const CONVERSATION_TAIL_SIZE=40,CONVERSATION_MAX_DELTA=80,CONVERSATION_OLDER_PAGE_SIZE=40;
const conversationLegacyScopes=new Set(),conversationNoTailScopes=new Set();

function conversationProtocolScope(){return typeof activeConversationCacheScope==='function'?activeConversationCacheScope():''}

function conversationMessagesPath(id,have,revision,stamp,opts={}){
  const scope=opts.scope??conversationProtocolScope(),legacy=conversationLegacyScopes.has(scope);
  const base='/api/sessions/'+id+'/messages';
  const ws=opts.windowStart??0;
  const noTail=opts.noTail||conversationNoTailScopes.has(scope)||(legacy&&typeof isShareGuest==='function'&&isShareGuest());
  if(opts.before!==undefined&&!legacy)return base+'?before='+opts.before+'&limit='+CONVERSATION_OLDER_PAGE_SIZE+'&pv=3';
  if(opts.before!==undefined)return base;
  if(!(have>0)||opts.tailOnly)return noTail?base:base+'?tail='+CONVERSATION_TAIL_SIZE+'&pv='+(legacy?2:3);
  let path=base+'?since='+(ws+have);
  if(!legacy){
    path+='&ws='+ws+'&max_delta='+CONVERSATION_MAX_DELTA;
    if(!opts.incrementalOnly)path+='&tail_fallback='+CONVERSATION_TAIL_SIZE;
  }
  // Old protocol signatures describe the entire prefix, unavailable for a window.
  if(legacy&&ws>0)return noTail?base:base+'?tail='+CONVERSATION_TAIL_SIZE+'&pv=2';
  if(revision>=0)path+='&rev='+encodeURIComponent(String(revision));
  if(stamp)path+='&stamp='+encodeURIComponent(String(stamp));
  return path+'&pv='+(legacy?2:3)
}

async function fetchConversationMessages(id,have,revision,stamp,opts={},fetcher=fetchBoardJson){
  const scope=opts.scope??conversationProtocolScope(),options={...opts,scope};
  const read=async()=>{
    const path=conversationMessagesPath(id,have,revision,stamp,options);
    const data=await fetcher(path);
    if(data?.backgroundHttpStatus===400)throw Object.assign(Error('HTTP 400'),{status:400});
    // pv=2 tail replies have no explicit reset marker, but replace the local window.
    return data&&path.includes('?tail=')?{...data,window_reset:true}:data
  };
  for(let attempt=0;attempt<3;attempt++){
    try{return await read()}
    catch(e){
      if(!(e?.status===400||/HTTP\s*400\b/.test(String(e?.message))))throw e;
      if(!conversationLegacyScopes.has(scope)){
        conversationLegacyScopes.add(scope);
      }else if(conversationMessagesPath(id,have,revision,stamp,options).includes('?tail=')){
        conversationNoTailScopes.add(scope);
      }else throw e;
    }
  }
  throw Object.assign(Error('HTTP 400'),{status:400});
}

function messageResponseWindowStart(data,previousStart,previousLength){
  if(data.window_reset===true||!Number.isInteger(data.start))return data.window_start??data.start??0;
  if(data.window_start!==undefined)return data.window_start;
  if(data.start===0)return 0;
  return previousLength?previousStart:data.start
}

function updateConversationWindow(start,total,hasMore){
  if(typeof serverWindowStart==='number')serverWindowStart=start;
  if(typeof serverTotalMessages==='number')serverTotalMessages=total;
  if(typeof hasOlderMessages==='boolean')hasOlderMessages=hasMore;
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
  let prevMessages=serverMessages,prevWindowStart=typeof serverWindowStart==='number'?serverWindowStart:0;
  const coldStale=typeof sessionInitialSyncPending==='boolean'&&sessionInitialSyncPending
    &&!!currentTaskStampMismatch();
  function currentTaskStampMismatch(){return tasks.find(t=>t.session_id===id)?.content_stamp!==shownStamp}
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
    prevMessages=serverMessages;
    prevWindowStart=typeof serverWindowStart==='number'?serverWindowStart:0;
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
      const stamp=currentTask()?.content_stamp;
      const quiet=typeof remoteMessageReadIsRecent==='function'
        ?remoteMessageReadIsRecent(recentRemoteMessageRead,id,stamp,epoch,generation)
        :!!(stamp&&recentRemoteMessageRead&&recentRemoteMessageRead.id===id&&recentRemoteMessageRead.stamp===stamp
          &&recentRemoteMessageRead.epoch===epoch&&recentRemoteMessageRead.generation===generation
          &&Date.now()-recentRemoteMessageRead.at>=0&&Date.now()-recentRemoteMessageRead.at<1500);
      if(!reloading&&!syncFailed&&isRemoteBoardTransport()&&quiet){finishCachedMessageSync();return}
      const have=fullReload?0:serverMessages.length;
      fullReload=false;
      target.stamp=currentTask()?.content_stamp;
      if(typeof messagesLoading!=='undefined')messagesLoading=true;
      showSync();
      const timeoutMs=(typeof boardBase!=='undefined'&&boardBase)||isRemoteBoardTransport()?25000:15000;
      data=await fetchConversationMessages(id,have,shownRevision,shownStamp,{windowStart:prevWindowStart},path=>fetchBoardJson(path,{signal:controller.signal,priority:'high',expectedStamp:target.stamp},timeoutMs));
    }
    if(controller.signal.aborted||(typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(epoch)))return;
    if(selected!==id||generation!==selectionGeneration)return;const merged=mergeMessages(serverMessages,data,typeof serverWindowStart==='number'?serverWindowStart:prevWindowStart); // kept on one line: tests/test_conversation_scroll.cjs matches this text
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
    if(data.stamp&&(!target.stamp||data.stamp===target.stamp)){
      if(isRemoteBoardTransport())recentRemoteMessageRead={id,stamp:data.stamp,epoch,generation,at:Date.now()};
    }else if(data.stamp&&target.stamp&&data.stamp!==target.stamp){
      scheduleStaleStampRetry(id,target.stamp,epoch,generation);
    }
    if(typeof olderMessagesError==='string')olderMessagesError='';
    if(refreshAfterPrefetch)scheduleStaleStampRetry(id,currentTask()?.content_stamp,epoch,generation);
    const nextWindowStart=messageResponseWindowStart(data,prevWindowStart,prevMessages.length);
    const nextTotal=data.total??nextWindowStart+merged.length;
    const windowReset=data.window_reset===true||(prevMessages.length>0&&nextWindowStart>=prevWindowStart+prevMessages.length)
      ||(coldStale&&nextWindowStart!==prevWindowStart);
    updateConversationWindow(nextWindowStart,nextTotal,data.has_more??nextWindowStart>0);
    const cacheOpts={source:'user',windowStart:nextWindowStart,total:nextTotal};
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
        if(stampChanged||revisionChanged)messageCache.save(id,serverMessages,shownRevision,shownStamp,cacheOpts);
        showSync();
        if(outboxChanged||pruned||metricsChanged||followupRunChanged||queuedChanged)renderConversation();
        if(('followup' in data||metricsChanged||queuedChanged)&&typeof showTask==='function')showTask();
        if(typeof syncSelectedViewedState==='function')syncSelectedViewedState();
        return
      }
      shownRevision=data.revision;
      serverMessages=merged;
      messageCache.save(id,serverMessages,data.revision,shownStamp,cacheOpts);
      if(typeof applyDraftPhotoBlobsForSession==='function')applyDraftPhotoBlobsForSession(id,serverMessages);
      if(typeof applyRecentSessionPhotoBlobs==='function')applyRecentSessionPhotoBlobs(id,serverMessages);
      pruneOptimisticForSelected(id);
      showSync();
      renderConversation(windowReset?{windowReset:true}:undefined);
      if(typeof showTask==='function')showTask();
      if(typeof syncSelectedViewedState==='function')syncSelectedViewedState()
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

let olderMessagesJob=null;
function loadOlderMessages({all=false}={}){
  const id=selected,generation=selectionGeneration,epoch=prefetchComputerEpoch();
  if(!id)return Promise.resolve();
  if(olderMessagesJob?.id===id&&olderMessagesJob.generation===generation&&olderMessagesJob.epoch===epoch)return olderMessagesJob.promise;
  const job={id,generation,epoch,promise:null};
  olderMessagesJob=job;
  if(typeof loadingOlderMessages==='boolean')loadingOlderMessages=true;
  if(typeof olderMessagesError==='string')olderMessagesError='';
  const current=()=>selected===id&&generation===selectionGeneration&&epoch===prefetchComputerEpoch();
  job.promise=Promise.resolve().then(async()=>{
    try{
      do{
        if(!current())return;
        const ws=typeof serverWindowStart==='number'?serverWindowStart:0;
        if(ws<=0)return;
        const beforeMessages=serverMessages;
        const data=await fetchConversationMessages(id,0,undefined,undefined,{before:ws});
        if(!current())return;
        // A tail refresh during the page request invalidates its boundary.
        const nowWs=typeof serverWindowStart==='number'?serverWindowStart:0;
        const merged=nowWs===ws?mergeOlderMessagePage(serverMessages,ws,data):null;
        if(!merged){
          fullReload=true;
          if(typeof olderMessagesError==='string')olderMessagesError='历史边界已变化，正在加载最新消息…';
          await refreshMessages();
          return
        }
        serverMessages=merged.messages;
        updateConversationWindow(merged.windowStart,merged.total,merged.hasMore);
        messageCache.save(id,serverMessages,shownRevision,shownStamp,{source:'user',windowStart:merged.windowStart,total:merged.total});
        renderConversation({prependOlder:true});
        if(!all||!merged.hasMore||serverMessages===beforeMessages)return;
      }while(current())
    }catch(e){
      if(current()&&typeof olderMessagesError==='string')olderMessagesError='暂时无法加载更早消息，请重试';
    }finally{
      if(olderMessagesJob===job){
        olderMessagesJob=null;
        if(typeof loadingOlderMessages==='boolean')loadingOlderMessages=false;
        if(current()&&typeof syncOlderConversationButton==='function'&&typeof messageNodes!=='undefined')
          syncOlderConversationButton(messageNodes.get('older-messages-bar'));
      }
    }
  });
  return job.promise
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
const REMOTE_PREFETCH_LIMIT=8;
const REMOTE_OTHER_PREFETCH_LIMIT=4;
const REMOTE_PREFETCH_CONCURRENCY=2;
const REMOTE_RUNNING_PREFETCH_COOLDOWN_MS=9000;
const remoteRunningPrefetchedAt=new Map();
const LOCAL_PREFETCH_CONCURRENCY=3;
let prefetchEpoch=null,prefetchAgain=false;

// Badge visibility follows a fresh local snapshot, with a bounded fail-open grace period.
const UNREAD_PREFETCH_HOLD_MAX_TASKS=8,UNREAD_PREFETCH_HOLD_MAX_MS=3500;
const unreadPrefetchHolds=new Map(),releasedUnreadHolds=new Map();
let unreadHoldEpoch=null,unreadHoldWorkers=0;
function clearUnreadPrefetchHold(key){
  const hold=unreadPrefetchHolds.get(key);
  if(hold)clearTimeout(hold.timer);
  unreadPrefetchHolds.delete(key);
}
function syncUnreadPrefetchHoldScope(scope){
  const epoch=prefetchComputerEpoch();
  if(unreadHoldEpoch!==epoch){
    for(const key of unreadPrefetchHolds.keys())clearUnreadPrefetchHold(key);
    releasedUnreadHolds.clear();
    unreadHoldEpoch=epoch;
  }
  for(const [key,hold] of unreadPrefetchHolds)if(hold.scope!==scope)clearUnreadPrefetchHold(key);
}
function isUnreadPrefetchHeld(id,compIdOrScope=activeConversationCacheScope()){
  const scope=compIdOrScope===activeConversationCacheScope()||String(compIdOrScope).startsWith('pc:')?compIdOrScope
    :typeof computerCacheScope==='function'?computerCacheScope(compIdOrScope):compIdOrScope;
  const hold=unreadPrefetchHolds.get(scope+id);
  return !!hold&&hold.epoch===prefetchComputerEpoch();
}
function releaseUnreadPrefetchHold(scope,id,stamp,{cached=false}={}){
  const key=scope+id,hold=unreadPrefetchHolds.get(key);
  if(!hold||hold.stamp!==stamp)return;
  clearUnreadPrefetchHold(key);
  if(hold.epoch!==prefetchComputerEpoch()||scope!==activeConversationCacheScope())return;
  if(!cached)releasedUnreadHolds.set(key,stamp);
  const task=tasks.find(task=>task.session_id===id);
  if(task?.content_stamp!==stamp||task._unreadPrefetchHeld!==true)return;
  task.unread=true;
  delete task._unreadPrefetchHeld;
  if(typeof syncRunningRecentFinished==='function')syncRunningRecentFinished();
  if(typeof syncActiveComputerMetrics==='function')syncActiveComputerMetrics();
  if(typeof renderList==='function')renderList();
}
function applyUnreadPrefetchHolds(items,{scope=activeConversationCacheScope(),authoritative}={}){
  syncUnreadPrefetchHoldScope(scope);
  if(authoritative!==true||(typeof isShareGuest==='function'&&isShareGuest())
    ||typeof messageCache==='undefined'||!messageCache?.peek||!messageCache?.load)return items;
  for(const [key,stamp] of releasedUnreadHolds){
    const task=items.find(task=>scope+task?.session_id===key);
    if(!task||!task.unread||task.content_stamp!==stamp)releasedUnreadHolds.delete(key);
  }
  const eligible=task=>task?.unread&&!task.unread_viewed&&!task.board_archived&&task.is_repo_integrator!==true
    &&task.session_id!==selected&&task.content_stamp
    &&!(typeof isRunning==='function'?isRunning(task):task.status==='running'||task.status==='starting'||task.status==='launching'||task.team?.status==='running')
    &&!hasFreshPrefetch(task,messageCache.peek(task.session_id))
    &&releasedUnreadHolds.get(scope+task.session_id)!==task.content_stamp;
  const candidates=items.filter(eligible).sort((a,b)=>prefetchActivity(b)-prefetchActivity(a)).slice(0,UNREAD_PREFETCH_HOLD_MAX_TASKS);
  const held=new Set(candidates.map(task=>task.session_id));
  for(const [key,hold] of unreadPrefetchHolds){
    const task=items.find(task=>task?.session_id===hold.id);
    if(!held.has(hold.id)||task?.content_stamp!==hold.stamp)clearUnreadPrefetchHold(key);
  }
  return items.map(task=>{
    if(!held.has(task?.session_id))return task;
    const key=scope+task.session_id;
    if(!unreadPrefetchHolds.has(key)){
      const hold={id:task.session_id,scope,stamp:task.content_stamp,epoch:prefetchComputerEpoch(),timer:null};
      hold.timer=setTimeout(()=>releaseUnreadPrefetchHold(scope,hold.id,hold.stamp,{cached:false}),UNREAD_PREFETCH_HOLD_MAX_MS);
      hold.timer?.unref?.();
      unreadPrefetchHolds.set(key,hold);
    }
    return {...task,unread:false,_unreadPrefetchHeld:true};
  });
}
function kickUnreadPrefetchHolds(){
  const scope=activeConversationCacheScope();
  syncUnreadPrefetchHoldScope(scope);
  for(const hold of unreadPrefetchHolds.values()){
    if(unreadHoldWorkers>=2)break;
    if(hold.job)continue;
    unreadHoldWorkers++;
    hold.job=(async()=>{
      try{
        const task=tasks.find(task=>task.session_id===hold.id);
        if(!task||task.content_stamp!==hold.stamp)return;
        const cached=await waitForMessageSource(Promise.resolve(messageCache.load(hold.id)),null,messageCacheWaitMs());
        if(unreadPrefetchHolds.get(scope+hold.id)!==hold||hold.epoch!==prefetchComputerEpoch())return;
        if(hasFreshPrefetch(task,cached)){
          releaseUnreadPrefetchHold(scope,hold.id,hold.stamp,{cached:true});
          return;
        }
        const data=await prefetchSession(task,{unreadHold:true});
        if(data&&data.stamp!==hold.stamp&&!hasFreshPrefetch(task,messageCache.peek(hold.id))){
          await new Promise(resolve=>setTimeout(resolve,400));
          if(unreadPrefetchHolds.get(scope+hold.id)===hold&&hold.epoch===prefetchComputerEpoch()
            &&tasks.find(task=>task.session_id===hold.id)?.content_stamp===hold.stamp){
            await prefetchSession(task,{unreadHold:true});
          }
        }
      }catch(e){}finally{
        unreadHoldWorkers--;
        if(unreadPrefetchHolds.get(scope+hold.id)===hold){
          releaseUnreadPrefetchHold(scope,hold.id,hold.stamp,{cached:hasFreshPrefetch({content_stamp:hold.stamp},messageCache.peek(hold.id))});
        }
        kickUnreadPrefetchHolds();
      }
    })();
  }
}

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
  // select() enters here before changing selected; release the badge without cancelling its shared read.
  if(!intentOnly&&id)releaseUnreadPrefetchHold(activeConversationCacheScope(),id,keepStamp,{cached:false});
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
  claimRequest=()=>true,intent=false,unreadHold=false}={}){
  const id=task.session_id,stamp=task.content_stamp;
  const key=prefetchSessionKey(id),epoch=prefetchComputerEpoch();
  const completed=pendingCompletedPrefetches();
  const inflight=findInflightPrefetch(id,stamp);
  if(inflight){
    if(intent)inflight.intent=true;
    if(unreadHold)inflight.unreadHold=true;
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
    releaseUnreadPrefetchHold(activeConversationCacheScope(),id,stamp,{cached:true});
    return
  }
  const prefetchScope=scheduled&&source==='prefetch'&&!messageCache.openedAt?.(id)?activeConversationCacheScope():undefined;
  const releaseSlot=prefetchScope!==undefined&&!peeked?messageCache.reservePrefetchSlot?.(prefetchScope):undefined;
  if(releaseSlot===null)return;
  const controller=typeof AbortController==='function'?new AbortController():null;
  const entry={key,epoch,stamp,controller,intent,unreadHold,foreground:false,promise:null};
  inflightPrefetches.set(key,entry);
  const signal=controller?.signal;
  const isCurrent=()=>!signal?.aborted&&epoch===prefetchComputerEpoch()&&key===prefetchSessionKey(id)&&inflightPrefetches.get(key)===entry;
  const userInitiated=()=>entry.foreground||entry.intent||entry.unreadHold;
  const canFetch=()=>isCurrent()&&(userInitiated()||canRequest());
  const mustUseDelta=()=>incrementalOnly&&!userInitiated();
  const fetchMessages=async path=>{
    if(mustUseDelta()&&!path.includes('?since='))return null;
    if(!canFetch()||(!userInitiated()&&!claimRequest()))return null;
    let stop;
    const aborted=new Promise(resolve=>{
      stop=()=>resolve(null);
      signal?.addEventListener('abort',stop,{once:true});
      if(signal?.aborted)stop();
    });
    try{return await Promise.race([fetchBoardJson(path,{signal,priority:(entry.foreground||entry.intent)?'high':(entry.unreadHold?'normal':'low'),background:!userInitiated(),brokerWatch:false,expectedStamp:stamp}),aborted])}
    catch(e){if(signal?.aborted)return null;throw e}
    finally{signal?.removeEventListener('abort',stop)}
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
        releaseUnreadPrefetchHold(activeConversationCacheScope(),id,stamp,{cached:true});
        return null
      }
      const old=cached?.messages||[];
      if(mustUseDelta()&&(!old.length||!(cached?.revision>=0)))return null;
      let data=await fetchConversationMessages(id,old.length,cached?.revision,cached?.stamp,{windowStart:cached?.windowStart??0,incrementalOnly:mustUseDelta()},fetchMessages);
      if(!data||!isCurrent())return null;
      let merged=mergeMessages(old,data,cached?.windowStart??0);
      if(merged===null&&old.length){
        if(mustUseDelta())return null;
        data=await fetchConversationMessages(id,0,undefined,undefined,{},fetchMessages);
        if(!data||!isCurrent())return null;
        merged=mergeMessages([],data)
      }
      if(merged===null)return null;
      const nextWindowStart=messageResponseWindowStart(data,cached?.windowStart??0,old.length);
      const current=tasks.find(t=>t.session_id===id);
      if(id!==selected&&current?.content_stamp===stamp&&data.stamp===stamp&&!current.board_archived){
        const latest=messageCache.peek(id);
        if(!latest||latest===cached||latest.stamp!==stamp){
          messageCache.save(id,merged,data.revision,data.stamp??null,{source:isActiveConversation(current)?'active':'prefetch',prefetchScope,windowStart:nextWindowStart,total:data.total});
          if(Array.isArray(data.outbox)&&typeof reconcileOutbox==='function')reconcileOutbox(id,data.outbox,{knownMessages:merged})
        }
        if(hasFreshPrefetch(current,messageCache.peek(id)))completed.delete(id);
      }
      return {...data,unchanged:false,window_reset:true,start:nextWindowStart,window_start:nextWindowStart,has_more:data.has_more??nextWindowStart>0,messages:merged}
    }catch(e){return null}
    finally{
      if(epoch===prefetchComputerEpoch()&&key===prefetchSessionKey(id)
        &&(!entry.unreadHold||hasFreshPrefetch(task,messageCache.peek(id)))){
        releaseUnreadPrefetchHold(activeConversationCacheScope(),id,stamp,{cached:hasFreshPrefetch(task,messageCache.peek(id))});
      }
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
  return task.status==='completed'&&(task.unread||task._unreadPrefetchHeld)
}

function hasFreshPrefetch(task,cached){
  return !!(cached&&cached.stamp===task.content_stamp&&cached.revision>=0)
}

function prefetchPriority(task,completed=pendingCompletedPrefetches(),scope=activeConversationCacheScope()){
  if(task.unread||task._unreadPrefetchHeld||isPriorityCompletedPrefetch(task,completed))return 0;
  if(isActiveConversation(task))return 1;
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
      const byPriority=[[],[]];
      const available=new Set();
      for(const task of tasks){
        if(!task?.session_id||task.session_id===selected||task.board_archived)continue;
        available.add(task.session_id);
        // Held unread snapshots belong exclusively to the bounded hold worker pool.
        if(isUnreadPrefetchHeld(task.session_id)||!task.content_stamp)continue;
        const cached=messageCache.peek?.(task.session_id);
        if(hasFreshPrefetch(task,cached))completed.delete(task.session_id);
        const priority=prefetchPriority(task,completed);
        if(priority===2)continue;
        if(remote&&priority===1&&running(task)&&cached&&
          remoteRunningPrefetchedAt.has(prefetchSessionKey(task.session_id)))continue;
        byPriority[priority].push(task);
      }
      for(const id of completed)if(!available.has(id))completed.delete(id);
      const priorityActivity=task=>Math.max(messageCache.openedAt?.(task.session_id)||0,prefetchActivity(task)*1000);
      byPriority[0].sort((a,b)=>Number(completed.has(b.session_id))-Number(completed.has(a.session_id))
        ||prefetchActivity(b)-prefetchActivity(a));
      byPriority[1].sort((a,b)=>priorityActivity(b)-priorityActivity(a));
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
        let next=0;
        async function worker(){
          while(next<batch.length&&canStart()&&!prefetchAgain){
            const candidate=batch[next++];
            const task=tasks.find(t=>t.session_id===candidate.session_id);
            if(task?.content_stamp===candidate.content_stamp&&task.session_id!==selected&&!task.board_archived
              &&!isUnreadPrefetchHeld(task.session_id)
              &&!hasFreshPrefetch(task,messageCache.peek?.(task.session_id))){
              const key=prefetchSessionKey(task.session_id);
              const result=await prefetchSession(task,{
                scheduled:true,incrementalOnly:remote&&priority===1&&!!messageCache.peek?.(task.session_id)?.messages?.length&&messageCache.peek(task.session_id).revision>=0,canRequest,claimRequest,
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
  if(!id)return Promise.resolve(null);
  if(opts?.force!==true&&opts?.bypassBroker!==true&&questionLoadingPromise&&questionLoadingSessionId===id&&questionLoadingEpoch===myEpoch)return questionLoadingPromise;
  const reqSeq=++questionRequestSeq;
  const isCurrent=()=>reqSeq===questionRequestSeq&&selected===id&&
    (typeof isCurrentComputerEpoch!=='function'||isCurrentComputerEpoch(myEpoch));
  questionLoadingSessionId=id;
  questionLoadingEpoch=myEpoch;
  questionInFlightCount++;
  questionLoading=true;
  const load=(async()=>{
    try{
      const currentTask=typeof tasks!=='undefined'&&Array.isArray(tasks)?tasks.find(t=>t.session_id===id):null;
      const fetchOpts={};
      if(opts?.force===true||opts?.bypassBroker===true)fetchOpts.bypassBroker=true;
      if(currentTask&&!(typeof isShareGuest==='function'&&isShareGuest())&&
        !(typeof tasksHydratedFromCache==='boolean'&&tasksHydratedFromCache)&&
        !(currentTask.awaiting==='question'&&!Array.isArray(currentTask.pending_questions))){
        fetchOpts.expectedQuestionIds=Array.isArray(currentTask.pending_questions)
          ?currentTask.pending_questions
            .filter(g=>g&&g.id&&!(typeof isQuestionAnsweredLocally==='function'&&isQuestionAnsweredLocally(id,g.id)))
            .map(g=>String(g.id))
          :[]
      }
      const data=await fetchBoardJson('/api/sessions/'+id+'/questions',fetchOpts);
      if(!isCurrent())return null;
      questionConnected=!!data.connected;
      if(data.connected){
        const pending=Array.isArray(data.pending)?data.pending:[];
        questionGroups=pending.filter(g=>g&&!(typeof isQuestionAnsweredLocally==='function'&&isQuestionAnsweredLocally(id,g.id)));
        $('question-notice').textContent=''
      }
      renderQuestions();
      if(!data.connected&&questionGroups.length)$('question-notice').textContent='问题连接暂不可用，已保留填写内容；连接恢复后可提交';
      return data
    }catch(e){
      if(isCurrent()&&questionGroups.length){
        questionConnected=false;
        renderQuestions();
        $('question-notice').textContent='问题连接暂不可用，已保留填写内容'
      }
      return null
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
