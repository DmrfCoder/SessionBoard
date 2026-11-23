// Refreshing the session list.

function refresh(){
  if(refreshBusy){refreshAgain=true;return refreshBusy}
  refreshBusy=(async()=>{
    try{
      do{refreshAgain=false;await refreshOnce()}while(refreshAgain)
    }finally{refreshBusy=null}
  })();
  return refreshBusy
}

async function refreshOnce(){
  try{
    const data=await fetchBoardJson('/api/sessions');
    tasks=data.sessions;
    if(typeof Tatai!=='undefined'&&Tatai.capabilities&&typeof Tatai.capabilities.detectFromSessions==='function')Tatai.capabilities.detectFromSessions(tasks);
    if(typeof readingIds!=='undefined'&&readingIds.size){
      for(const t of tasks)if(readingIds.has(t.session_id)&&t.status==='completed')t.unread=false
    }
    antigravityStatus=data.antigravity||null;
    if(selected&&serverMessages.length&&selectedProvider()&&messageNodes.labelProvider!==selectedProvider())renderConversation();
    $('total').textContent=tasks.length;
    $('running').textContent=tasks.filter(x=>x.status==='running').length;
    $('connection').textContent=uiText('sidebar.connected','看板服务已连接');
    $('connection').title=uiText('sidebar.connected','看板服务已连接');
    $('connection').className='connection';
    if(!selected&&!draft&&tasks.length&&matchMedia('(min-width:761px)').matches){
      const wanted=pathSelection();
      select(wanted&&tasks.some(x=>x.session_id===wanted)?wanted:tasks[0].session_id,true)
    }else{
      renderList();
      showTask();
      const current=tasks.find(x=>x.session_id===selected),behind=!current?.content_stamp||current.content_stamp!==shownStamp||syncFailed||Date.now()-lastMessagesAt>10000;
      const curRunKey=selected?(selected+':'+(current?.status==='running')):'';
      if(selected&&serverMessages.length&&typeof lastSelectedRunning!=='undefined'&&lastSelectedRunning&&lastSelectedRunning.startsWith(selected+':')&&lastSelectedRunning!==curRunKey)renderConversation();
      if(typeof lastSelectedRunning!=='undefined')lastSelectedRunning=curRunKey;
      await Promise.all([behind?refreshMessages():null,refreshFollowup(),refreshQuestions(),current&&typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.syncSession==='function'?Tatai.approvals.syncSession(current):null]);
      showSync();
      if(typeof maybeMarkSelectedRead==='function')maybeMarkSelectedRead(false);
      prefetchConversations()
    }
  }catch(e){
    $('connection').textContent='连接中断';
    $('connection').title=uiText('sidebar.disconnected','看板服务连接中断');
    $('connection').className='connection error';
    $('relay-state').textContent=uiText('sidebar.disconnected','看板服务连接中断');
    $('relay-state').className='relay-state disconnected';
    $('channel-dot')?.classList?.toggle?.('disconnected',true)
  }
}
