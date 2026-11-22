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
    antigravityStatus=data.antigravity||null;
    if(selected&&serverMessages.length&&selectedProvider()&&messageNodes.labelProvider!==selectedProvider())renderConversation();
    $('total').textContent=tasks.length;
    $('running').textContent=tasks.filter(x=>x.status==='running').length;
    $('connection').textContent=uiText('sidebar.connected','看板服务已连接');
    $('connection').className='connection';
    if(!selected&&!draft&&tasks.length&&matchMedia('(min-width:761px)').matches){
      const wanted=pathSelection();
      select(wanted&&tasks.some(x=>x.session_id===wanted)?wanted:tasks[0].session_id)
    }else{
      renderList();
      showTask();
      const current=tasks.find(x=>x.session_id===selected),behind=!current?.content_stamp||current.content_stamp!==shownStamp||syncFailed||Date.now()-lastMessagesAt>10000;
      await Promise.all([behind?refreshMessages():null,refreshFollowup(),refreshQuestions(),current&&typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.syncSession==='function'?Tatai.approvals.syncSession(current):null]);
      showSync();
      prefetchConversations()
    }
  }catch(e){
    $('connection').textContent=uiText('sidebar.disconnected','看板服务连接中断');
    $('connection').className='connection error';
    $('relay-state').textContent=uiText('sidebar.disconnected','看板服务连接中断');
    $('relay-state').className='relay-state disconnected'
  }
}
