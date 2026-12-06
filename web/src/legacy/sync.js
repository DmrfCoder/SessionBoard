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
  if(pendingRead||task.unread){pendingRead=false;markRead(selected)}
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
    if(item.state==='failed')continue;
    const appears=serverMessages.some(message=>message.role==='user'&&message.request_id&&message.request_id===item.requestId)||item.baselineMatches!==undefined&&landedCount(item)>item.baselineMatches||item.baselineMatches===undefined&&serverMessages.slice(item.baselineCount).some(message=>message.role==='user'&&typeof message.text==='string'&&(item.text?(message.text===item.text||message.text.includes(item.text)):((item.photos?.length||item.images?.length||item.imageIds?.length)&&message.images?.length)));
    if(appears){
      if(typeof seedMatchedServerMessageImages==='function')seedMatchedServerMessageImages(item,serverMessages);
      for(const photo of item.photos||[])URL.revokeObjectURL(photo.url);
      optimistic.splice(index,1);
      removed=true
    }
  }
  return removed
}

async function loadMessages(){
  const id=selected,generation=selectionGeneration;
  if(!id)return;
  const isRelayMode=typeof Tatai!=='undefined'&&!!Tatai.net?.isRelay;
  if(isRelayMode&&!fullReload&&serverMessages.length===0&&typeof pendingCacheLoad!=='undefined'&&pendingCacheLoad&&pendingCacheLoad.id===id&&pendingCacheLoad.generation===generation){
    try{
      await Promise.race([
        pendingCacheLoad.promise,
        new Promise(resolve=>setTimeout(resolve,500)),
      ])
    }catch(e){}
    if(selected!==id||generation!==selectionGeneration)return;
  }
  if(!fullReload&&shownRevision>=0&&serverMessages.length>0&&!syncFailed){
    const curTask=Array.isArray(tasks)?tasks.find(x=>x.session_id===id):null;
    const hasPendingLocal=(typeof optimisticItems==='function'&&optimisticItems(id).length>0)||(Array.isArray(curTask?.pending_outbox)&&curTask.pending_outbox.length>0)||(typeof queuedMessages!=='undefined'&&Array.isArray(queuedMessages)&&queuedMessages.length>0);
    if(curTask&&curTask.status!=='running'&&curTask.status!=='launching'&&!hasPendingLocal&&curTask.content_stamp&&curTask.content_stamp===shownStamp){
      if(typeof messagesLoading!=='undefined')messagesLoading=false;
      if(typeof sessionInitialSyncPending!=='undefined')sessionInitialSyncPending=false;
      lastMessagesAt=Date.now();
      showSync();
      maybeMarkSelectedRead(true);
      return
    }
  }
  const have=fullReload?0:serverMessages.length;
  fullReload=false;
  const controller=new AbortController();
  messagesAbort=controller;
  if(typeof messagesLoading!=='undefined')messagesLoading=true;
  showSync();
  try{
    let msgUrl='/api/sessions/'+id+'/messages';
    if(have){
      msgUrl+='?since='+have;
      if(shownRevision>=0)msgUrl+='&rev='+encodeURIComponent(String(shownRevision));
      if(shownStamp)msgUrl+='&stamp='+encodeURIComponent(String(shownStamp));
    }
    const data=await fetchBoardJson(msgUrl,{signal:controller.signal});
    if(selected!==id||generation!==selectionGeneration)return;const merged=mergeMessages(serverMessages,data); // kept on one line: tests/test_conversation_scroll.cjs matches this text
    syncFailed=false;
    if(typeof messagesLoading!=='undefined')messagesLoading=false;
    if(typeof sessionInitialSyncPending!=='undefined')sessionInitialSyncPending=false;
    lastMessagesAt=Date.now();
    if(merged===null){fullReload=true;messagesAgain=true;return}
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
    if(Array.isArray(data.outbox)&&typeof reconcileOutbox==='function'){outboxChanged=reconcileOutbox(id,data.outbox)}
    const stampChanged=data.stamp!==undefined&&data.stamp!==shownStamp;
    if(data.stamp!==undefined)shownStamp=data.stamp;
    if(data.revision===shownRevision&&merged.length===serverMessages.length){
      const pruned=pruneOptimisticForSelected(id);
      if(stampChanged)messageCache.save(id,serverMessages,shownRevision,shownStamp);
      if(outboxChanged||pruned||metricsChanged||followupRunChanged||queuedChanged)renderConversation();
      if(('followup' in data||metricsChanged||queuedChanged)&&typeof showTask==='function')showTask();
      showSync();
      maybeMarkSelectedRead(true);
      return
    }
    shownRevision=data.revision;
    serverMessages=merged;
    messageCache.save(id,serverMessages,data.revision,shownStamp);
    if(typeof applyDraftPhotoBlobsForSession==='function')applyDraftPhotoBlobsForSession(id,serverMessages);
    if(typeof applyRecentSessionPhotoBlobs==='function')applyRecentSessionPhotoBlobs(id,serverMessages);
    pruneOptimisticForSelected(id);
    renderConversation();
    if(typeof showTask==='function')showTask();
    showSync();
    maybeMarkSelectedRead(true)
  }catch(e){
    if(selected!==id||generation!==selectionGeneration)return;
    if(typeof messagesLoading!=='undefined')messagesLoading=false;
    if(typeof sessionInitialSyncPending!=='undefined')sessionInitialSyncPending=false;
    syncFailed=true;
    showSync();
    if(shownRevision<0&&!optimisticItems(id).length)messages.replaceChildren(empty('暂时无法读取对话。'))
  }finally{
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
  if(loadingNow&&(initialPending||stale||shownRevision<0))return'正在加载最新消息…';
  if(!stale){staleSince=0;return''}
  if(!staleSince){staleSince=Date.now();setTimeout(showSync,450)}
  return Date.now()-staleSince>400?'正在同步最新内容…':''
}

function showSync(){
  const el=$('sync-state');
  if(!el)return;
  const text=syncText();
  el.textContent=text;
  el.hidden=!text;
  el.classList.toggle('error',syncFailed&&!!text);
  el.classList.toggle('loading',!syncFailed&&!!text)
}

// Unread sessions that changed (plus running, pending-outbox, and recently active ones) are fetched in the background, so opening one shows its latest turn at once.
async function prefetchConversations(){
  if(prefetching||document.visibilityState==='hidden')return;
  const myEpoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const staleComputer=()=>typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch);
  prefetching=true;
  try{
    const candidates=tasks
      .filter(t=>t&&t.session_id&&t.session_id!==selected&&!t.board_archived&&t.content_stamp)
      .sort((a,b)=>{
        const aHot=(Array.isArray(a.pending_outbox)&&a.pending_outbox.length>0)||a.status==='running'||a.status==='launching'?1:0;
        const bHot=(Array.isArray(b.pending_outbox)&&b.pending_outbox.length>0)||b.status==='running'||b.status==='launching'?1:0;
        if(aHot!==bHot)return bHot-aHot;
        const aUnread=a.unread?1:0,bUnread=b.unread?1:0;
        if(aUnread!==bUnread)return bUnread-aUnread;
        return Number(b.last_activity_at||b.updated_at||0)-Number(a.last_activity_at||a.updated_at||0)
      })
      .slice(0,12);
    let fetched=0;
    for(const task of candidates){
      if(document.visibilityState==='hidden'||staleComputer())break;
      const id=task.session_id;
      if(id===selected)continue;
      const cached=await messageCache.load(id);
      if(staleComputer())break;
      if(cached?.stamp===task.content_stamp)continue;
      const old=cached?.messages||[];
      let pUrl='/api/sessions/'+id+'/messages';
      if(old.length){
        pUrl+='?since='+old.length;
        if(Number.isFinite(cached?.revision)&&cached.revision>=0)pUrl+='&rev='+encodeURIComponent(String(cached.revision));
        if(cached?.stamp)pUrl+='&stamp='+encodeURIComponent(String(cached.stamp));
      }
      let data=await fetchBoardJson(pUrl),merged=mergeMessages(old,data);
      if(staleComputer())break;
      if(merged===null&&old.length){
        data=await fetchBoardJson('/api/sessions/'+id+'/messages');
        if(staleComputer())break;
        merged=mergeMessages([],data)
      }
      if(merged&&id!==selected&&!staleComputer()){
        messageCache.save(id,merged,data.revision,data.stamp??null);
        if(Array.isArray(data.outbox)&&typeof reconcileOutbox==='function')reconcileOutbox(id,data.outbox)
      }
      fetched++;
      if(fetched>=3)break
    }
  }catch(e){}finally{prefetching=false}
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
