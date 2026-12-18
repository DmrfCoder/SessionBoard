// Keeping the open conversation and its questions in step with the board.

// One conversation request at a time, so replies can never land out of order; a request made meanwhile runs right after.
function isDetailVisibleForRead(){
  if(typeof document!=='undefined'&&document.visibilityState==='hidden')return false;
  if(typeof isMobileLayout==='function'&&isMobileLayout())return !!$('shell')?.classList?.contains?.('mobile-detail');
  return true
}

function maybeMarkSelectedRead(freshMessages=false){
  if(!selected||draft||shownRevision<0||!isDetailVisibleForRead())return;
  const task=Array.isArray(tasks)?tasks.find(x=>x.session_id===selected):null;
  if(!task||task.status!=='completed')return;
  if(!freshMessages&&task.content_stamp&&task.content_stamp!==shownStamp)return;
  pendingRead=false;
  if(task.unread)markRead(selected)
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
  if(typeof messagesLoading!=='undefined')messagesLoading=false;
  if(typeof sessionInitialSyncPending!=='undefined')sessionInitialSyncPending=false;
  lastMessagesAt=Date.now();
  showSync();
  maybeMarkSelectedRead(true)
}

function conversationMessagesPath(id,have,revision,stamp){
  let path='/api/sessions/'+id+'/messages';
  if(have){
    path+='?since='+have;
    if(revision>=0)path+='&rev='+encodeURIComponent(String(revision));
    if(stamp)path+='&stamp='+encodeURIComponent(String(stamp));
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
  const currentTask=()=>Array.isArray(tasks)?tasks.find(t=>t.session_id===id):null;
  const controller=new AbortController();
  messagesAbort=controller;
  try{
    const inflight=!fullReload&&findInflightPrefetch(id,currentTask()?.content_stamp);
    let prefetched=null;
    if(inflight?.incrementalOnly){
      cancelMessagePrefetch(inflight);
    }else if(inflight){
      inflight.foreground=true;
      if(typeof messagesLoading!=='undefined')messagesLoading=true;
      if(currentTask()?.unread)showSync();
      else Promise.resolve().then(()=>{
        if(!controller.signal.aborted&&selected===id&&generation===selectionGeneration)showSync()
      });
      prefetched=waitForMessageSource(inflight.promise,controller.signal,isRemoteBoardTransport()?2500:1200);
    }
    if(!fullReload&&serverMessages.length===0&&typeof pendingCacheLoad!=='undefined'&&pendingCacheLoad?.id===id&&pendingCacheLoad.generation===generation){
      const openingSource=prefetched?Promise.race([pendingCacheLoad.promise,prefetched]):pendingCacheLoad.promise;
      await waitForMessageSource(openingSource,controller.signal,messageCacheWaitMs());
      if(controller.signal.aborted||selected!==id||generation!==selectionGeneration)return;
    }
    if(selectedMessagesAreFresh(currentTask())){
      if(prefetched)cancelMessagePrefetch(inflight);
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
      if(typeof messagesLoading!=='undefined')messagesLoading=true;
      showSync();
      data=await fetchBoardJson(conversationMessagesPath(id,have,shownRevision,shownStamp),{signal:controller.signal,priority:'high'});
    }
    if(controller.signal.aborted)return;
    if(selected!==id||generation!==selectionGeneration)return;const merged=mergeMessages(serverMessages,data); // kept on one line: tests/test_conversation_scroll.cjs matches this text
    syncFailed=false;
    if(typeof messagesLoading!=='undefined')messagesLoading=false;
    if(typeof sessionInitialSyncPending!=='undefined')sessionInitialSyncPending=false;
    lastMessagesAt=Date.now();
    if(merged===null){fullReload=true;messagesAgain=true;return}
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
    if(data.unchanged===true||(merged===serverMessages&&data.revision===shownRevision&&!stampChanged)){
      const revisionChanged=data.revision!==shownRevision;
      shownRevision=data.revision;
      const pruned=pruneOptimisticForSelected(id);
      if(stampChanged||revisionChanged)messageCache.save(id,serverMessages,shownRevision,shownStamp,{source:'user'});
      showSync();
      if(outboxChanged||pruned||metricsChanged||followupRunChanged||queuedChanged)renderConversation();
      if(('followup' in data||metricsChanged||queuedChanged)&&typeof showTask==='function')showTask();
      maybeMarkSelectedRead(!refreshAfterPrefetch);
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
    if(typeof showTask==='function')showTask();
    maybeMarkSelectedRead(!refreshAfterPrefetch)
  }catch(e){
    if(selected!==id||generation!==selectionGeneration)return;
    if(typeof cancelConversationLoading==='function')cancelConversationLoading();
    if(typeof messagesLoading!=='undefined')messagesLoading=false;
    if(typeof sessionInitialSyncPending!=='undefined')sessionInitialSyncPending=false;
    syncFailed=true;
    showSync();
    if(shownRevision<0&&!optimisticItems(id).length)messages.replaceChildren(empty('暂时无法读取对话。'))
  }finally{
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
const pendingCompletedPrefetches=new Set();
const CONVERSATION_PREFETCH_LIMIT=32;
const RECENT_HISTORY_PREFETCH_LIMIT=24;
const REMOTE_PREFETCH_LIMIT=2;
const REMOTE_PREFETCH_CONCURRENCY=1;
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
  return (typeof activeComputerScope==='function'?activeComputerScope():'')+id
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

function cancelOtherMessagePrefetches(id,{intentOnly=false}={}){
  const keep=prefetchSessionKey(id),epoch=prefetchComputerEpoch();
  for(const entry of inflightPrefetches.values()){
    if(entry.key===keep&&entry.epoch===epoch)continue;
    if(!intentOnly||(entry.intent&&!entry.foreground))cancelMessagePrefetch(entry)
  }
}

function canPrefetchRemoteDelta(task,cached){
  return !!messageCache.openedAt?.(task.session_id)&&cached?.revision>=0
    &&!!cached.messages?.length&&cached.stamp!==task.content_stamp
}

function prefetchSession(task,{scheduled=false,incrementalOnly=false,canRequest=()=>true,intent=false}={}){
  const id=task.session_id,stamp=task.content_stamp;
  const key=prefetchSessionKey(id),epoch=prefetchComputerEpoch();
  const inflight=findInflightPrefetch(id,stamp);
  if(inflight&&!(intent&&inflight.incrementalOnly)){
    if(intent)inflight.intent=true;
    return inflight.promise
  }
  const previous=inflightPrefetches.get(key);
  if(previous){
    if(previous.foreground)return previous.promise;
    cancelMessagePrefetch(previous)
  }
  const source=isActiveConversation(task)?'active':'prefetch';
  const peeked=messageCache.peek(id);
  if(incrementalOnly&&!canPrefetchRemoteDelta(task,peeked))return;
  if(peeked&&peeked.stamp===stamp&&peeked.revision>=0&&peeked.source===effectiveMessageCacheSource(peeked.source,source))return;
  const prefetchScope=scheduled&&source==='prefetch'&&!messageCache.openedAt?.(id)?activeConversationCacheScope():undefined;
  const releaseSlot=prefetchScope!==undefined&&!peeked?messageCache.reservePrefetchSlot?.(prefetchScope):undefined;
  if(releaseSlot===null)return;
  const controller=typeof AbortController==='function'?new AbortController():null;
  const entry={key,epoch,stamp,controller,incrementalOnly,intent,foreground:false,promise:null};
  inflightPrefetches.set(key,entry);
  const signal=controller?.signal;
  const isCurrent=()=>!signal?.aborted&&epoch===prefetchComputerEpoch()&&key===prefetchSessionKey(id)&&inflightPrefetches.get(key)===entry;
  const canFetch=()=>isCurrent()&&(entry.foreground||canRequest());
  const fetchMessages=(path)=>waitForMessageSource(fetchBoardJson(path,{
    signal,priority:entry.foreground?'high':undefined,
  }),signal);
  entry.promise=(async()=>{
    try{
      const cached=peeked?(messageCache.setSource?.(id,source)||peeked)
        :await waitForMessageSource(messageCache.load(id,{source,prefetchScope}),signal,messageCacheWaitMs());
      if(!canFetch()||(cached?.stamp===stamp&&cached.revision>=0))return null;
      const old=cached?.messages||[];
      let data=await fetchMessages(conversationMessagesPath(id,old.length,cached?.revision,cached?.stamp));
      if(!data||!isCurrent())return null;
      let merged=mergeMessages(old,data);
      if(merged===null&&old.length){
        if(incrementalOnly||!canFetch())return null;
        data=await fetchMessages(conversationMessagesPath(id,0));
        if(!data||!isCurrent())return null;
        merged=mergeMessages([],data)
      }
      if(merged===null)return null;
      const current=tasks.find(t=>t.session_id===id);
      if(id!==selected&&current?.content_stamp===stamp&&!current.board_archived){
        const latest=messageCache.peek(id);
        if(!latest||latest===cached||latest.stamp!==stamp){
          messageCache.save(id,merged,data.revision,data.stamp??null,{source:isActiveConversation(current)?'active':'prefetch',prefetchScope});
          if(Array.isArray(data.outbox)&&typeof reconcileOutbox==='function')reconcileOutbox(id,data.outbox,{knownMessages:merged})
        }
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
    cancelOtherMessagePrefetches(id,{intentOnly:true});
    return prefetchSession(task,{intent:true})
  }
}

function prefetchActivity(task){
  return Number(task.last_activity_at||task.updated_at||0)
}

function prefetchPriority(task,completed=pendingCompletedPrefetches,scope=activeConversationCacheScope()){
  if(messageCache.openedAt?.(task.session_id,scope)||isActiveConversation(task))return 1;
  if(task.status==='completed'&&(task.unread||completed.has(task.session_id)||prefetchActivity(task)>Date.now()/1000-60))return 2;
  return 3
}

async function prefetchConversations(completedIds=[]){
  if(typeof isShareGuest==='function'&&isShareGuest())return;
  const epoch=prefetchComputerEpoch();
  if(prefetchEpoch!==epoch){
    prefetchEpoch=epoch;
    prefetching=false;
    pendingCompletedPrefetches.clear();
  }
  for(const id of completedIds){
    pendingCompletedPrefetches.add(id);
    if(pendingCompletedPrefetches.size>CONVERSATION_PREFETCH_LIMIT)pendingCompletedPrefetches.delete(pendingCompletedPrefetches.values().next().value);
  }
  if(document.visibilityState==='hidden')return;
  if(prefetching){prefetchAgain=true;return}
  prefetching=true;
  try{
    const canContinue=()=>epoch===prefetchComputerEpoch()&&document.visibilityState!=='hidden';
    const canRequest=()=>canContinue()&&!foregroundMessagesBusy();
    const remote=isRemoteBoardTransport();
    const concurrency=remote?REMOTE_PREFETCH_CONCURRENCY:LOCAL_PREFETCH_CONCURRENCY;
    do{
      prefetchAgain=false;
      await messageCache.syncSources?.(tasks);
      // Desktop auto-selection starts its message request synchronously, without returning it.
      while(canContinue()&&foregroundMessagesBusy())await foregroundMessagesBusy();
      if(!canContinue())break;
      if(prefetchAgain)continue;
      const byPriority=[[],[],[]];
      for(const task of tasks){
        if(!task?.session_id||task.session_id===selected||task.board_archived||!task.content_stamp)continue;
        if(remote){
          const cached=messageCache.peek?.(task.session_id);
          if(canPrefetchRemoteDelta(task,cached))byPriority[0].push(task);
          continue
        }
        const priority=prefetchPriority(task);
        if(priority!==3||task.status==='completed')byPriority[priority-1].push(task);
      }
      const priorityActivity=task=>Math.max(messageCache.openedAt?.(task.session_id)||0,prefetchActivity(task)*1000);
      byPriority[0].sort((a,b)=>priorityActivity(b)-priorityActivity(a));
      byPriority[1].sort((a,b)=>Number(pendingCompletedPrefetches.has(b.session_id))-Number(pendingCompletedPrefetches.has(a.session_id))
        ||prefetchActivity(b)-prefetchActivity(a));
      pendingCompletedPrefetches.clear();
      const recentOrder=typeof promptTime==='function'?promptTime:prefetchActivity;
      byPriority[2].sort((a,b)=>recentOrder(b)-recentOrder(a)||a.session_id.localeCompare(b.session_id));
      byPriority[2].splice(RECENT_HISTORY_PREFETCH_LIMIT);
      // Cap the window before checking freshness, so warm entries keep their slots across polls.
      let remaining=remote?REMOTE_PREFETCH_LIMIT:CONVERSATION_PREFETCH_LIMIT;
      for(const [priority,group] of byPriority.entries()){
        if(priority===1)remaining=Math.min(remaining,messageCache.prefetchSlots?.(activeConversationCacheScope())??remaining);
        if(!remaining||!canRequest())break;
        const batch=group.slice(0,remaining);
        remaining-=batch.length;
        let next=0;
        async function worker(){
          while(next<batch.length&&canRequest()){
            const candidate=batch[next++];
            const task=tasks.find(t=>t.session_id===candidate.session_id);
            if(task?.content_stamp===candidate.content_stamp&&task.session_id!==selected&&!task.board_archived){
              await prefetchSession(task,{scheduled:true,incrementalOnly:remote,canRequest});
            }
          }
        }
        await Promise.all(Array.from({length:Math.min(concurrency,batch.length)},worker));
      }
    }while(canRequest()&&prefetchAgain&&!remote)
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
