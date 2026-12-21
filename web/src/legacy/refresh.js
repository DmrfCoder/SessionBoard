// Refreshing the session list.

function refresh(){
  if(globalThis.document?.visibilityState==='hidden')return;
  if(refreshBusy){refreshAgain=true;return refreshBusy}
  const myEpoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const job=(async()=>{
    try{
      do{
        refreshAgain=false;
        await refreshOnce(myEpoch,{visibleOnly:true});
        if(typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch))break
      }while(refreshAgain&&globalThis.document?.visibilityState!=='hidden')
    }finally{if(refreshBusy===job)refreshBusy=null}
  })();
  refreshBusy=job;
  return job
}

let lastSelectedSyncSig='';

function selectedListSyncState(current,{cachedBehind,syncSigChanged,statusChanged}){
  const isEffectiveRunning=!!(current?.team
    ?current.team.status==='running'
    :current?.status==='running'||(typeof followup!=='undefined'&&['starting','running'].includes(followup?.status)));
  const active=isEffectiveRunning||!!(current&&(
    typeof taskNeedsLiveMessageSync==='function'&&taskNeedsLiveMessageSync(current)));
  const changed=!!(current?.content_stamp&&current.content_stamp!==shownStamp)
    ||cachedBehind||syncSigChanged||statusChanged;
  const behind=!current?.content_stamp||changed||syncFailed||(active&&Date.now()-lastMessagesAt>10000);
  const questions=active||changed||!!current?.pending_questions?.length
    ||(typeof questionGroups!=='undefined'&&questionGroups.length>0);
  return {isEffectiveRunning,behind,questions,followupActive:active&&!behind}
}

function shouldRefreshListedMessages(current,{behind,statusChanged,syncSigChanged}){
  return behind&&(statusChanged||syncSigChanged||syncFailed
    ||typeof hasCurrentMessageRequest!=='function'||!hasCurrentMessageRequest(current))
}

function saveSessionListSnapshot(installedHosts=null){
  if(typeof boardSnapshotCache==='undefined'||typeof boardSnapshotCache?.save!=='function')return;
  let list=typeof teamGateSnapshotTasks==='function'?teamGateSnapshotTasks(tasks):tasks;
  if(typeof archiveSnapshotTasks==='function')list=archiveSnapshotTasks(list);
  else if(typeof confirmedReadSnapshot==='function')list=list.map(task=>confirmedReadSnapshot(task));
  list=list.filter(task=>task&&!task.is_draft_creating);
  boardSnapshotCache.save(typeof activeComputerScope==='function'?activeComputerScope():'',{tasks:list,selected,installedHosts});
}

function renderRelayConnectionStatus(state){
  const connection=$('connection');
  const channel=$('relay-state');
  const dot=$('channel-dot');
  const recovering=state==='loading';
  const online=state==='online';
  const label=recovering?'重连中…':online?uiText('sidebar.connected','看板服务已连接'):'连接中断';
  const detail=recovering||online?label:uiText('sidebar.disconnected','看板服务连接中断');
  if(connection){
    connection.textContent=label;
    connection.title=detail;
    connection.className=online?'connection':'connection '+(recovering?'loading recovering':'error')
  }
  if(typeof Tatai!=='undefined')Tatai.tabBadge?.setConnectionStatus?.(state);
  if(!online&&channel){
    channel.textContent=detail;
    channel.className='relay-state '+(recovering?'recovering':'disconnected');
  }
  if(!online)dot?.classList?.toggle?.('disconnected',!recovering);
  dot?.classList?.toggle?.('recovering',recovering)
}

async function refreshOnce(expectedEpoch,{visibleOnly=false}={}){
  const myEpoch=expectedEpoch!==undefined?expectedEpoch:(typeof currentComputerEpoch==='function'?currentComputerEpoch():'');
  const startedAt=Date.now();
  const relay=typeof Tatai!=='undefined'?Tatai.relay:null;
  const relaySession=relay?.connection?.status?.session;
  const staleComputer=()=>typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch);
  const paused=()=>visibleOnly&&globalThis.document?.visibilityState==='hidden';
  const showRefreshError=()=>{
    if(staleComputer()||paused())return;
    const status=relay?.connection?.status;
    if(status?.state==='connected'&&status.session!==relaySession)return;
    renderRelayConnectionStatus(relay?.isRecovering?.()?'loading':'error')
  };
  if(paused())return;
  if(typeof isShareGuest==='function'&&isShareGuest()){
    if(typeof Tatai!=='undefined')Tatai.quickLinks?.update();
    try{
      const data=await fetchBoardJson('/api/share/session');
      if(staleComputer()||paused())return;
      const previous=tasks[0];
      if(data.share&&typeof Tatai!=='undefined'&&Tatai.shareGuest?.updateShare){
        Tatai.shareGuest.updateShare(data.share);
      }
      tasks=data.session?[data.session]:[];
      if(typeof applyMarkedReadStamps==='function')tasks=applyMarkedReadStamps(tasks,undefined,true,startedAt);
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
      const statusChanged=previous?.session_id===current.session_id&&previous.status!==current.status;
      const sync=selectedListSyncState(current,{cachedBehind,syncSigChanged,statusChanged});
      if(outboxChanged)renderConversation();
      const pullMessages=shouldRefreshListedMessages(current,{...sync,statusChanged,syncSigChanged});
      await Promise.all([sync.questions?refreshQuestions():null,pullMessages?refreshMessages():null,sync.followupActive?refreshFollowup():null]);
      if(staleComputer())return;
      showSync();
    }catch(e){showRefreshError()}
    return
  }
  try{
    const data=await fetchBoardJson('/api/sessions');
    if(staleComputer()||paused())return;
    const previousStates=new Map(tasks.map(t=>[t.session_id,{status:t.status,stamp:t.content_stamp}]));
    const previousSelected=selected&&!draft?tasks.find(task=>task.session_id===selected):null;
    if(typeof syncScopedSessionReads==='function')syncScopedSessionReads();
    tasks=typeof applySessionListOverrides==='function'?applySessionListOverrides(data.sessions,{startedAt}):data.sessions;
    if(typeof applySessionListOverrides!=='function'&&typeof applyMarkedReadStamps==='function')tasks=applyMarkedReadStamps(tasks,undefined,true,startedAt);
    if(typeof applyPendingNewSessions==='function')tasks=applyPendingNewSessions(tasks);
    if(typeof hydrateTasksWithTeamDetails==='function')hydrateTasksWithTeamDetails(tasks);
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
    // Full lists from older boards already include the details this view needs.
    if(current?.team?.enabled&&typeof current.team.slim==='boolean'&&typeof refreshSessionTeamDetail==='function'&&(
      current.team.slim||previousSelected?.content_stamp!==current.content_stamp||
      sessionTeamStateSignature(previousSelected?.team)!==sessionTeamStateSignature(current.team)
    ))void refreshSessionTeamDetail(selected);
    if(current&&typeof reconcileTeamGateFromMessages==='function')reconcileTeamGateFromMessages(current);
    if(current&&typeof hydratePendingQuestionsFromTask==='function'){
      hydratePendingQuestionsFromTask(selected,current,{fromListRefresh:true})
    }
    saveSessionListSnapshot(data.installed_hosts||null);
    const outboxChanged=typeof reconcileTasksPendingOutbox==='function'?reconcileTasksPendingOutbox(tasks):false;
    if(typeof Tatai!=='undefined'&&Tatai.capabilities&&typeof Tatai.capabilities.detectFromSessions==='function')Tatai.capabilities.detectFromSessions(data.sessions);
    antigravityStatus=data.antigravity||null;
    if(data.installed_hosts&&typeof setInstalledHosts==='function')setInstalledHosts(data.installed_hosts);
    else if(typeof syncQuotaVisibility==='function')syncQuotaVisibility();
    if(typeof Tatai!=='undefined')Tatai.quickLinks?.update(data.ui_preferences);
    if(data.ui_preferences&&typeof Tatai!=='undefined'&&typeof Tatai.computers?.syncPreferences==='function'){
      Tatai.computers.syncPreferences(data.ui_preferences,(typeof currentActiveComputerId==='function'?currentActiveComputerId():'')||'local');
    }
    if(selected&&serverMessages.length&&selectedProvider()&&messageNodes.labelProvider!==selectedProvider())renderConversation();
    const ordinary=tasks.filter(task=>task.is_repo_integrator!==true);
    $('total').textContent=ordinary.length;
    $('running').textContent=ordinary.filter(task=>!task.board_archived&&(
      typeof isRunningListTask==='function'?isRunningListTask(task)
        :task.status==='running'||task.status==='launching'||task.is_draft_creating
    )).length;
    if(typeof syncActiveComputerMetrics==='function')syncActiveComputerMetrics();
    if(!relay||relay.connection?.status?.state==='connected'&&!relay.connection.status.recovering){
      renderRelayConnectionStatus('online')
    }
    const firstSession=!selected&&!draft&&(
      ordinary.find(task=>!task.is_draft_creating)||tasks.find(task=>!task.is_draft_creating)
    );
    if(firstSession&&matchMedia('(min-width:761px)').matches){
      const wanted=pathSelection();
      select(wanted&&tasks.some(x=>x.session_id===wanted)?wanted:firstSession.session_id,true)
    }else{
      renderList();
      showTask();
      if(selected&&!draft&&typeof refreshArchiveBinding==='function')void refreshArchiveBinding();
      if(!selected&&!draft&&!tasks.length&&messages?.firstElementChild?.classList?.contains?.('conv-loading-shell'))messages.replaceChildren(empty('请选择左侧任务'));
      const pendingSig=Array.isArray(current?.pending_outbox)?current.pending_outbox.map(x=>(x?.requestId||'')+':'+(x?.state||'')+':'+(x?.updatedAt||'')).join('|'):'';
      const curSyncSig=selected&&!draft?(selected+'|'+(current?.content_stamp||'')+'|'+pendingSig):'';
      const syncSigChanged=!!(selected&&!draft&&lastSelectedSyncSig&&lastSelectedSyncSig.startsWith(selected+'|')&&lastSelectedSyncSig!==curSyncSig);
      lastSelectedSyncSig=curSyncSig;
      const cachedSel=selected&&typeof messageCache!=='undefined'&&typeof messageCache?.peek==='function'?messageCache.peek(selected):null;
      const cachedBehind=!!(cachedSel?.stamp&&current?.content_stamp&&cachedSel.stamp!==current.content_stamp);
      const previous=current&&previousStates.get(current.session_id);
      const statusChanged=!!(previous&&previous.status!==current.status);
      const {isEffectiveRunning,behind,questions,followupActive}=selectedListSyncState(current,{cachedBehind,syncSigChanged,statusChanged});
      const staleMin=current&&typeof runningStaleSeconds==='function'?Math.floor(runningStaleSeconds(current,Date.now(),typeof latestServerMessageMs==='function'?latestServerMessageMs(current):0)/60):0;
      const subSig=(isEffectiveRunning&&Array.isArray(current?.active_subagents)?current.active_subagents:[]).map(s=>(s?.id||'')+':'+(s?.name||'')+':'+(s?.summary||'')+':'+Math.floor(Number(s?.updated_at||0))).join('|');
      const curRunKey=selected?(selected+':'+isEffectiveRunning+':'+staleMin+':'+subSig):'';
      const staleLiveDom=!isEffectiveRunning&&(messageNodes?.has?.('live-thinking')||messageNodes?.has?.('live-subagents'));
      if(selected&&!draft&&outboxChanged)renderConversation();
      else if(selected&&(serverMessages.length||subSig||messageNodes?.has?.('live-subagents')||messageNodes?.has?.('live-thinking'))&&typeof lastSelectedRunning!=='undefined'&&((lastSelectedRunning&&lastSelectedRunning.startsWith(selected+':')&&lastSelectedRunning!==curRunKey)||(!lastSelectedRunning&&subSig&&!behind)||staleLiveDom))renderConversation();
      if(typeof lastSelectedRunning!=='undefined')lastSelectedRunning=curRunKey;
      await Promise.all([
        selected&&!draft&&questions?refreshQuestions():null,
        selected&&!draft&&shouldRefreshListedMessages(current,{behind,statusChanged,syncSigChanged})?refreshMessages():null,
        selected&&!draft&&followupActive?refreshFollowup():null,
        current&&typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.syncSession==='function'?Tatai.approvals.syncSession(current):null
      ]);
      if(staleComputer())return;
      showSync();
    }
    if(!staleComputer()&&!paused())void prefetchConversations(completedChanges);
  }catch(e){
    showRefreshError()
  }
}
