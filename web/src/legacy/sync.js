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
  messagesBusy=(async()=>{
    try{
      do{messagesAgain=false;await loadMessages()}while(messagesAgain&&selected)
    }finally{messagesBusy=null}
  })();
  return messagesBusy
}

async function loadMessages(){
  const id=selected,generation=selectionGeneration;
  if(!id)return;
  const have=fullReload?0:serverMessages.length;
  fullReload=false;
  const controller=new AbortController();
  messagesAbort=controller;
  try{
    const data=await fetchBoardJson('/api/sessions/'+id+'/messages'+(have?'?since='+have:''),{signal:controller.signal});
    if(selected!==id||generation!==selectionGeneration)return;const merged=mergeMessages(serverMessages,data); // kept on one line: tests/test_conversation_scroll.cjs matches this text
    syncFailed=false;
    lastMessagesAt=Date.now();
    if(merged===null){fullReload=true;messagesAgain=true;return}
    const stampChanged=data.stamp!==undefined&&data.stamp!==shownStamp;
    if(data.stamp!==undefined)shownStamp=data.stamp;
    if(data.revision===shownRevision&&merged.length===serverMessages.length){
      if(stampChanged)messageCache.save(id,serverMessages,shownRevision,shownStamp);
      showSync();
      maybeMarkSelectedRead(true);
      return
    }
    shownRevision=data.revision;
    serverMessages=merged;
    messageCache.save(id,serverMessages,data.revision,shownStamp);
    const optimistic=optimisticItems(id);
    for(let index=optimistic.length-1;index>=0;index--){
      const item=optimistic[index];
      if(item.state==='failed')continue;
      const appears=serverMessages.some(message=>message.role==='user'&&message.request_id&&message.request_id===item.requestId)||item.baselineMatches!==undefined&&landedCount(item)>item.baselineMatches||item.baselineMatches===undefined&&serverMessages.slice(item.baselineCount).some(message=>message.role==='user'&&typeof message.text==='string'&&(item.text?(message.text===item.text||message.text.includes(item.text)):((item.photos?.length||item.images?.length||item.imageIds?.length)&&message.images?.length)));
      if(appears){
        for(const photo of item.photos||[])URL.revokeObjectURL(photo.url);
        optimistic.splice(index,1)
      }
    }
    renderConversation();
    showSync();
    maybeMarkSelectedRead(true)
  }catch(e){
    if(selected!==id||generation!==selectionGeneration)return;
    syncFailed=true;
    showSync();
    if(shownRevision<0&&!optimisticItems(id).length)messages.replaceChildren(empty('暂时无法读取对话。'))
  }
}

function syncText(){
  if(!selected||draft)return'';
  if(syncFailed)return'同步失败，正在重试…';
  const task=tasks.find(x=>x.session_id===selected);
  if(!task?.content_stamp||task.content_stamp===shownStamp){staleSince=0;return''}
  if(!staleSince){staleSince=Date.now();setTimeout(showSync,1300)}
  return Date.now()-staleSince>1200?'正在同步最新内容…':''
}

function showSync(){
  const el=$('sync-state');
  if(!el)return;
  const text=syncText();
  el.textContent=text;
  el.hidden=!text;
  el.classList.toggle('error',syncFailed&&!!text)
}

// Unread sessions that changed are fetched in the background, so opening one shows its latest turn at once.
async function prefetchConversations(){
  if(prefetching||document.visibilityState==='hidden')return;
  prefetching=true;
  try{
    for(const task of tasks.filter(t=>t.session_id!==selected&&t.unread&&!t.board_archived&&t.content_stamp).slice(0,8)){
      const id=task.session_id,cached=await messageCache.load(id);
      if(cached?.stamp===task.content_stamp)continue;
      const old=cached?.messages||[];
      const data=await fetchBoardJson('/api/sessions/'+id+'/messages'+(old.length?'?since='+old.length:'')),merged=mergeMessages(old,data);
      if(merged&&id!==selected)messageCache.save(id,merged,data.revision,data.stamp??null);
      return
    }
  }catch(e){}finally{prefetching=false}
}

async function refreshQuestions(){
  const id=selected;
  if(!id||questionLoading)return;
  questionLoading=true;
  try{
    const data=await fetchBoardJson('/api/sessions/'+id+'/questions');
    if(selected!==id)return;
    questionConnected=!!data.connected;
    if(data.connected){
      questionGroups=data.pending||[];
      $('question-notice').textContent=''
    }
    renderQuestions();
    if(!data.connected&&questionGroups.length)$('question-notice').textContent='问题连接暂不可用，已保留填写内容；连接恢复后可提交'
  }catch(e){
    if(selected===id&&questionGroups.length){
      questionConnected=false;
      renderQuestions();
      $('question-notice').textContent='问题连接暂不可用，已保留填写内容'
    }
  }finally{questionLoading=false}
}
