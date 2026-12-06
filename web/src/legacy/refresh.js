// Refreshing the session list.

function refresh(){
  if(refreshBusy){refreshAgain=true;return refreshBusy}
  const myEpoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const job=(async()=>{
    try{
      do{
        refreshAgain=false;
        await refreshOnce(myEpoch);
        if(typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch))break
      }while(refreshAgain)
    }finally{if(refreshBusy===job)refreshBusy=null}
  })();
  refreshBusy=job;
  return job
}

let lastSelectedSyncSig='';

function saveSessionListSnapshot(installedHosts=null){
  if(typeof boardSnapshotCache==='undefined'||typeof boardSnapshotCache?.save!=='function')return;
  let list=typeof teamGateSnapshotTasks==='function'?teamGateSnapshotTasks(tasks):tasks;
  if(typeof archiveSnapshotTasks==='function')list=archiveSnapshotTasks(list);
  list=list.filter(task=>task&&!task.is_draft_creating);
  boardSnapshotCache.save(typeof activeComputerScope==='function'?activeComputerScope():'',{tasks:list,selected,installedHosts});
}

async function refreshOnce(expectedEpoch){
  const myEpoch=expectedEpoch!==undefined?expectedEpoch:(typeof currentComputerEpoch==='function'?currentComputerEpoch():'');
  const staleComputer=()=>typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch);
  if(typeof isShareGuest==='function'&&isShareGuest()){
    try{
      const data=await fetchBoardJson('/api/share/session');
      if(staleComputer())return;
      if(data.share&&typeof Tatai!=='undefined'&&Tatai.shareGuest?.updateShare){
        Tatai.shareGuest.updateShare(data.share);
      }
      tasks=data.session?[data.session]:[];
      if(typeof initialTasksLoaded==='boolean')initialTasksLoaded=true;
      if(typeof tasksHydratedFromCache==='boolean')tasksHydratedFromCache=false;
      const outboxChanged=typeof reconcileTasksPendingOutbox==='function'?reconcileTasksPendingOutbox(tasks):false;
      const current=tasks[0]||null;
      if(!current){
        selected=null;
        showTask();
        return;
      }
      if(selected!==current.session_id){
        select(current.session_id,false);
        return;
      }
      showTask();
      const pendingSig=Array.isArray(current.pending_outbox)?current.pending_outbox.map(x=>(x?.requestId||'')+':'+(x?.state||'')+':'+(x?.updatedAt||'')).join('|'):'';
      const curSyncSig=current.session_id+'|'+(current.content_stamp||'')+'|'+pendingSig;
      const syncSigChanged=!!(lastSelectedSyncSig&&lastSelectedSyncSig.startsWith(current.session_id+'|')&&lastSelectedSyncSig!==curSyncSig);
      lastSelectedSyncSig=curSyncSig;
      const cachedSel=typeof messageCache!=='undefined'&&typeof messageCache?.peek==='function'?messageCache.peek(current.session_id):null;
      const cachedBehind=!!(cachedSel?.stamp&&current.content_stamp&&cachedSel.stamp!==current.content_stamp);
      const behind=!current.content_stamp||current.content_stamp!==shownStamp||cachedBehind||syncSigChanged||syncFailed||Date.now()-lastMessagesAt>10000;
      if(outboxChanged)renderConversation();
      await Promise.all([refreshQuestions(),behind?refreshMessages():null,refreshFollowup()]);
      if(staleComputer())return;
      showSync();
    }catch(e){}
    return
  }
  try{
    const data=await fetchBoardJson('/api/sessions');
    if(staleComputer())return;
    const previousStates=new Map(tasks.map(t=>[t.session_id,{status:t.status,stamp:t.content_stamp}]));
    tasks=typeof applyPendingArchiveOverrides==='function'?applyPendingArchiveOverrides(data.sessions):data.sessions;
    if(typeof applyPendingNewSessions==='function')tasks=applyPendingNewSessions(tasks);
    if(typeof applyPendingTeamGateRulings==='function')tasks=applyPendingTeamGateRulings(tasks,myEpoch);
    const completedChanges=tasks.filter(task=>{
      const previous=previousStates.get(task.session_id);
      return task.status==='completed'&&previous&&(previous.status!=='completed'||previous.stamp!==task.content_stamp)
    }).map(task=>task.session_id);
    if(typeof initialTasksLoaded==='boolean')initialTasksLoaded=true;
    if(typeof tasksHydratedFromCache==='boolean')tasksHydratedFromCache=false;
    if(typeof markTasksOwnedByActiveComputer==='function')markTasksOwnedByActiveComputer();
    if(typeof pruneAnsweredQuestionsFromTask==='function'){
      for(const task of tasks)pruneAnsweredQuestionsFromTask(task)
    }
    const current=selected&&!draft?tasks.find(x=>x.session_id===selected):null;
    if(current&&typeof reconcileTeamGateFromMessages==='function')reconcileTeamGateFromMessages(current);
    if(current&&typeof hydratePendingQuestionsFromTask==='function'){
      hydratePendingQuestionsFromTask(selected,current,{fromListRefresh:true})
    }
    saveSessionListSnapshot(data.installed_hosts||null);
    const outboxChanged=typeof reconcileTasksPendingOutbox==='function'?reconcileTasksPendingOutbox(tasks):false;
    if(typeof Tatai!=='undefined'&&Tatai.capabilities&&typeof Tatai.capabilities.detectFromSessions==='function')Tatai.capabilities.detectFromSessions(tasks);
    if(typeof readingIds!=='undefined'&&readingIds.size){
      for(const t of tasks)if(readingIds.has(t.session_id)&&t.status==='completed')t.unread=false
    }
    if(typeof markedReadStamps!=='undefined'&&markedReadStamps.size){
      for(const t of tasks){
        const readStamp=markedReadStamps.get(t.session_id);
        if(!readStamp)continue;
        if(t.status==='completed'&&t.content_stamp===readStamp)t.unread=false;
        else markedReadStamps.delete(t.session_id)
      }
    }
    antigravityStatus=data.antigravity||null;
    if(data.installed_hosts&&typeof setInstalledHosts==='function')setInstalledHosts(data.installed_hosts);
    else if(typeof syncQuotaVisibility==='function')syncQuotaVisibility();
    if(data.ui_preferences&&typeof Tatai!=='undefined'&&typeof Tatai.computers?.syncPreferences==='function'){
      Tatai.computers.syncPreferences(data.ui_preferences,(typeof currentActiveComputerId==='function'?currentActiveComputerId():'')||'local');
    }
    if(selected&&serverMessages.length&&selectedProvider()&&messageNodes.labelProvider!==selectedProvider())renderConversation();
    $('total').textContent=tasks.length;
    $('running').textContent=tasks.filter(x=>x.status==='running'||x.status==='launching'||x.is_draft_creating).length;
    if(typeof syncActiveComputerMetrics==='function')syncActiveComputerMetrics();
    $('connection').textContent=uiText('sidebar.connected','看板服务已连接');
    $('connection').title=uiText('sidebar.connected','看板服务已连接');
    $('connection').className='connection';
    if(typeof Tatai!=='undefined'&&Tatai.tabBadge&&typeof Tatai.tabBadge.setConnectionStatus==='function')Tatai.tabBadge.setConnectionStatus('online');
    prefetchConversations(completedChanges);
    const firstSession=!selected&&!draft&&tasks.find(task=>!task.is_draft_creating);
    if(firstSession&&matchMedia('(min-width:761px)').matches){
      const wanted=pathSelection();
      select(wanted&&tasks.some(x=>x.session_id===wanted)?wanted:firstSession.session_id,true)
    }else{
      renderList();
      showTask();
      if(!selected&&!draft&&!tasks.length&&messages?.firstElementChild?.classList?.contains?.('conv-loading-shell'))messages.replaceChildren(empty('请选择左侧任务'));
      const pendingSig=Array.isArray(current?.pending_outbox)?current.pending_outbox.map(x=>(x?.requestId||'')+':'+(x?.state||'')+':'+(x?.updatedAt||'')).join('|'):'';
      const curSyncSig=selected&&!draft?(selected+'|'+(current?.content_stamp||'')+'|'+pendingSig):'';
      const syncSigChanged=!!(selected&&!draft&&lastSelectedSyncSig&&lastSelectedSyncSig.startsWith(selected+'|')&&lastSelectedSyncSig!==curSyncSig);
      lastSelectedSyncSig=curSyncSig;
      const cachedSel=selected&&typeof messageCache!=='undefined'&&typeof messageCache?.peek==='function'?messageCache.peek(selected):null;
      const cachedBehind=!!(cachedSel?.stamp&&current?.content_stamp&&cachedSel.stamp!==current.content_stamp);
      const behind=!current?.content_stamp||current.content_stamp!==shownStamp||cachedBehind||syncSigChanged||syncFailed||Date.now()-lastMessagesAt>10000;
      const staleMin=current&&typeof runningStaleSeconds==='function'?Math.floor(runningStaleSeconds(current,Date.now(),typeof latestServerMessageMs==='function'?latestServerMessageMs(current):0)/60):0;
      const isEffectiveRunning=current?.team?(current.team.status==='running'):(current?.status==='running'||(typeof followup!=='undefined'&&['starting','running'].includes(followup?.status)));
      const subSig=(isEffectiveRunning&&Array.isArray(current?.active_subagents)?current.active_subagents:[]).map(s=>(s?.id||'')+':'+(s?.name||'')+':'+(s?.summary||'')+':'+Math.floor(Number(s?.updated_at||0))).join('|');
      const curRunKey=selected?(selected+':'+isEffectiveRunning+':'+staleMin+':'+subSig):'';
      const staleLiveDom=!isEffectiveRunning&&(messageNodes?.has?.('live-thinking')||messageNodes?.has?.('live-subagents'));
      if(selected&&!draft&&outboxChanged)renderConversation();
      else if(selected&&(serverMessages.length||subSig||messageNodes?.has?.('live-subagents')||messageNodes?.has?.('live-thinking'))&&typeof lastSelectedRunning!=='undefined'&&((lastSelectedRunning&&lastSelectedRunning.startsWith(selected+':')&&lastSelectedRunning!==curRunKey)||(!lastSelectedRunning&&subSig&&!behind)||staleLiveDom))renderConversation();
      if(typeof lastSelectedRunning!=='undefined')lastSelectedRunning=curRunKey;
      await Promise.all([refreshQuestions(),behind?refreshMessages():null,refreshFollowup(),current&&typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.syncSession==='function'?Tatai.approvals.syncSession(current):null]);
      if(staleComputer())return;
      showSync();
      if(typeof maybeMarkSelectedRead==='function')maybeMarkSelectedRead(false);
    }
  }catch(e){
    if(staleComputer())return;
    $('connection').textContent='连接中断';
    $('connection').title=uiText('sidebar.disconnected','看板服务连接中断');
    $('connection').className='connection error';
    if(typeof Tatai!=='undefined'&&Tatai.tabBadge&&typeof Tatai.tabBadge.setConnectionStatus==='function')Tatai.tabBadge.setConnectionStatus('error');
    $('relay-state').textContent=uiText('sidebar.disconnected','看板服务连接中断');
    $('relay-state').className='relay-state disconnected';
    $('channel-dot')?.classList?.toggle?.('disconnected',true)
  }
}
