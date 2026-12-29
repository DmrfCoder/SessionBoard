// Refreshing the session list.

let refreshAgainOnlyBackground=true;
let lastListRefreshAt=-Infinity,lastListRefreshEpoch=null;
let selectedAuxSync=null;

function refresh({backgroundOnly=false}={}){
  if(globalThis.document?.visibilityState==='hidden')return;
  if(!backgroundOnly&&typeof kickTimer!=='undefined'&&kickTimer!==null){
    clearTimeout(kickTimer);
    kickTimer=null
  }
  if(refreshBusy){
    refreshAgainOnlyBackground=(!refreshAgain||refreshAgainOnlyBackground)&&backgroundOnly;
    refreshAgain=true;
    return refreshBusy
  }
  const myEpoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const job=(async()=>{
    try{
      for(;;){
        refreshAgain=false;
        lastListRefreshAt=Date.now();
        lastListRefreshEpoch=myEpoch;
        await refreshOnce(myEpoch,{visibleOnly:true,selectedEventDirty:!backgroundOnly});
        if(typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch))break;
        if(!refreshAgain||globalThis.document?.visibilityState==='hidden')break;
        backgroundOnly=refreshAgainOnlyBackground;
        if(backgroundOnly&&typeof remoteBackgroundDelay==='function'&&remoteBackgroundDelay(myEpoch)>0){
          refreshAgain=false;
          scheduleBoardKick(true,{debounce:false});
          break
        }
      }
    }finally{if(refreshBusy===job)refreshBusy=null}
  })();
  refreshBusy=job;
  return job
}

let lastSelectedSyncSig='';
const sessionsSyncStates=new Map();

function sessionsSyncScopeKey(){
  return typeof activeComputerScope==='function'?activeComputerScope():''
}

function sessionsSyncState(scope=sessionsSyncScopeKey()){
  let state=sessionsSyncStates.get(scope);
  if(!state){
    state={
      supported:false,rev:'',rowsById:new Map(),order:[],
      includeArchived:null,archivedCount:0,archivedByHost:{},
      excludedArchived:false,loadingArchived:false,
    };
    sessionsSyncStates.set(scope,state)
  }
  return state
}

function serverExcludedArchivedCount(host='all',scope=sessionsSyncScopeKey()){
  const state=sessionsSyncStates.get(scope);
  if(!state||!state.excludedArchived)return 0;
  if(!host||host==='all')return Number(state.archivedCount||0);
  return Number(state.archivedByHost?.[host]||0)
}

function isArchivedSessionsLoading(scope=sessionsSyncScopeKey()){
  const state=sessionsSyncStates.get(scope);
  return Boolean(state?.excludedArchived&&state?.loadingArchived)
}

function requestArchivedSessionsLoad(){
  const state=sessionsSyncState();
  if(!state.excludedArchived)return false;
  state.loadingArchived=true;
  if(typeof refresh==='function')void refresh();
  return true
}

function wantsArchivedSessions(){
  if(typeof statusFilter!=='undefined'&&statusFilter==='archived')return true;
  if(typeof showArchived!=='undefined'&&showArchived)return true;
  if(typeof selected!=='undefined'&&selected&&!(typeof draft!=='undefined'&&draft)){
    const cur=Array.isArray(tasks)?tasks.find(x=>x.session_id===selected):null;
    if(cur?.board_archived)return true
  }
  return false
}

function buildSessionsRequestPath(syncState,{wantArchived=false}={}){
  if(syncState.legacyFullOnly===true)return '/api/sessions';
  const params=['include_archived='+(wantArchived?'1':'0')];
  if(syncState.rev&&syncState.rowsById.size&&(syncState.includeArchived===wantArchived||!wantArchived&&syncState.includeArchived===null)){
    params.push('since_rev='+encodeURIComponent(syncState.rev))
  }
  return '/api/sessions?'+params.join('&')
}

function applySessionsResponsePayload(syncState,data){
  if(typeof data?.sessions_rev!=='string'&&typeof data?.include_archived!=='boolean'&&Array.isArray(data?.sessions)){
    syncState.legacyFullOnly=true
  }
  if(typeof data?.sessions_rev==='string'&&data.sessions_rev){
    syncState.supported=true
  }else if(typeof data?.include_archived==='boolean'){
    syncState.supported=true
  }
  const isDelta=data?.delta===true&&Array.isArray(data?.upserted);
  if(isDelta){
    if(!syncState.rev||data.base_rev!==syncState.rev)return null;
    const removed=new Set(Array.isArray(data.removed)?data.removed:[]);
    for(const sid of removed)syncState.rowsById.delete(sid);
    for(const row of data.upserted){
      if(row?.session_id)syncState.rowsById.set(row.session_id,row)
    }
    const nextOrder=Array.isArray(data.order)
      ?data.order.filter(sid=>syncState.rowsById.has(sid))
      :syncState.order.filter(sid=>!removed.has(sid)&&syncState.rowsById.has(sid));
    const seen=new Set(nextOrder);
    for(const row of data.upserted){
      if(row?.session_id&&!seen.has(row.session_id)){
        nextOrder.push(row.session_id);
        seen.add(row.session_id)
      }
    }
    syncState.order=nextOrder;
    if(typeof data.sessions_rev==='string'&&data.sessions_rev)syncState.rev=data.sessions_rev
  }else if(Array.isArray(data?.sessions)){
    syncState.rowsById=new Map();
    syncState.order=[];
    for(const row of data.sessions){
      if(!row?.session_id)continue;
      syncState.rowsById.set(row.session_id,row);
      syncState.order.push(row.session_id)
    }
    syncState.rev=typeof data.sessions_rev==='string'?data.sessions_rev:''
  }else{
    return null
  }
  if(typeof data?.include_archived==='boolean'){
    syncState.includeArchived=data.include_archived;
    syncState.excludedArchived=!data.include_archived
  }else{
    syncState.includeArchived=true;
    syncState.excludedArchived=false
  }
  if(typeof data?.archived_count==='number'&&Number.isFinite(data.archived_count)){
    syncState.archivedCount=Math.max(0,data.archived_count)
  }else if(!syncState.excludedArchived){
    syncState.archivedCount=0
  }
  syncState.archivedByHost=data?.archived_by_host&&typeof data.archived_by_host==='object'
    ?{...data.archived_by_host}:{};
  syncState.loadingArchived=false;
  return syncState.order.map(sid=>syncState.rowsById.get(sid)).filter(Boolean).map(row=>({...row}))
}

function selectedOutboxSignature(task){
  return Array.isArray(task?.pending_outbox)
    ?task.pending_outbox.map(x=>(x?.requestId||'')+':'+(x?.state||'')+':'+(x?.updatedAt||'')).join('|'):''
}

function selectedListSyncState(current,{
  cachedBehind,syncSigChanged,statusChanged,questionsChanged=false,selectedEventDirty=true,
  lastQuestionsAt=-Infinity,lastFollowupAt=-Infinity,
}){
  const isEffectiveRunning=!!(current?.team
    ?current.team.status==='running'
    :current?.status==='running'||(typeof followup!=='undefined'&&['starting','running'].includes(followup?.status)));
  const active=isEffectiveRunning||!!(current&&(
    typeof taskNeedsLiveMessageSync==='function'&&taskNeedsLiveMessageSync(current)));
  const changed=!!(current?.content_stamp&&current.content_stamp!==shownStamp)
    ||cachedBehind||syncSigChanged||statusChanged;
  const behind=!current?.content_stamp||changed||syncFailed||(active&&Date.now()-lastMessagesAt>10000);
  const now=Date.now();
  const questions=changed||questionsChanged||!!current?.pending_questions?.length
    ||(typeof questionGroups!=='undefined'&&questionGroups.length>0)
    ||(active&&(selectedEventDirty||now-lastQuestionsAt>=15000));
  const followupActive=active&&!behind&&(selectedEventDirty||now-lastFollowupAt>=10000);
  return {isEffectiveRunning,behind,questions,followupActive}
}

function shouldRefreshListedMessages(current,{behind,statusChanged,syncSigChanged}){
  return behind&&(!!(current?.content_stamp&&current.content_stamp!==shownStamp)||statusChanged||syncSigChanged||syncFailed
    ||typeof hasCurrentMessageRequest!=='function'||!hasCurrentMessageRequest(current))
}

function saveSessionListSnapshot(installedHosts=null){
  if(typeof boardSnapshotCache==='undefined'||typeof boardSnapshotCache?.save!=='function')return;
  let list=typeof teamGateSnapshotTasks==='function'?teamGateSnapshotTasks(tasks):tasks;
  if(typeof archiveSnapshotTasks==='function')list=archiveSnapshotTasks(list);
  else if(typeof confirmedReadSnapshot==='function')list=list.map(task=>confirmedReadSnapshot(task));
  list=list.filter(task=>task&&!task.is_draft_creating).map(task=>{
    if(!task._unreadPrefetchHeld)return task;
    const snapshot={...task,unread:true};
    delete snapshot._unreadPrefetchHeld;
    return snapshot;
  });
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

async function refreshOnce(expectedEpoch,{visibleOnly=false,forceIncludeArchived=false,selectedEventDirty=true}={}){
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
      const pendingSig=selectedOutboxSignature(current);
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
    const scopeKey=sessionsSyncScopeKey();
    const syncState=sessionsSyncState(scopeKey);
    const wantArchived=forceIncludeArchived||wantsArchivedSessions();
    let sessionsPath=buildSessionsRequestPath(syncState,{wantArchived});
    let data;
    try{data=await fetchBoardJson(sessionsPath,{priority:'high'})}
    catch(error){
      if((error?.status!==400&&error?.message!=='HTTP 400')||syncState.legacyFullOnly)throw error;
      syncState.legacyFullOnly=true;
      data=await fetchBoardJson('/api/sessions',{priority:'high'})
    }
    if(staleComputer()||paused())return;
    let rawSessions=applySessionsResponsePayload(syncState,data);
    if(rawSessions===null){
      syncState.rev='';
      syncState.rowsById=new Map();
      syncState.order=[];
      sessionsPath=buildSessionsRequestPath(syncState,{wantArchived});
      data=await fetchBoardJson(sessionsPath,{priority:'high'});
      if(staleComputer()||paused())return;
      rawSessions=applySessionsResponsePayload(syncState,data)||[];
    }
    if(syncState.excludedArchived&&!forceIncludeArchived&&!selected&&!draft&&typeof pathSelection==='function'){
      const wanted=pathSelection();
      if(wanted&&!rawSessions.some(x=>x.session_id===wanted)){
        return await refreshOnce(myEpoch,{visibleOnly,forceIncludeArchived:true,selectedEventDirty})
      }
    }
    const previousStates=new Map(tasks.map(t=>[t.session_id,{status:t.status,stamp:t.content_stamp}]));
    const previousSelected=selected&&!draft?tasks.find(task=>task.session_id===selected):null;
    if(typeof syncScopedSessionReads==='function')syncScopedSessionReads();
    tasks=typeof applySessionListOverrides==='function'?applySessionListOverrides(rawSessions,{startedAt}):rawSessions;
    if(typeof applySessionListOverrides!=='function'&&typeof applyMarkedReadStamps==='function')tasks=applyMarkedReadStamps(tasks,undefined,true,startedAt);
    if(typeof applyUnreadPrefetchHolds==='function')tasks=applyUnreadPrefetchHolds(tasks,{authoritative:true});
    if(typeof kickUnreadPrefetchHolds==='function')kickUnreadPrefetchHolds();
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
    if(typeof Tatai!=='undefined'&&Tatai.capabilities&&typeof Tatai.capabilities.detectFromSessions==='function')Tatai.capabilities.detectFromSessions(rawSessions);
    antigravityStatus=data.antigravity||null;
    if(data.installed_hosts&&typeof setInstalledHosts==='function')setInstalledHosts(data.installed_hosts);
    else if(typeof syncQuotaVisibility==='function')syncQuotaVisibility();
    if(typeof Tatai!=='undefined')Tatai.quickLinks?.update(data.ui_preferences);
    if(data.ui_preferences&&typeof syncLastTeamPresetPreference==='function'){
      syncLastTeamPresetPreference(data.ui_preferences,(typeof currentActiveComputerId==='function'?currentActiveComputerId():'')||'local');
    }
    if(data.ui_preferences&&typeof Tatai!=='undefined'&&typeof Tatai.computers?.syncPreferences==='function'){
      Tatai.computers.syncPreferences(data.ui_preferences,(typeof currentActiveComputerId==='function'?currentActiveComputerId():'')||'local');
    }
    if(selected&&serverMessages.length&&selectedProvider()&&messageNodes.labelProvider!==selectedProvider())renderConversation();
    const ordinary=tasks.filter(task=>task.is_repo_integrator!==true);
    const excludedArchived=serverExcludedArchivedCount('all',scopeKey);
    $('total').textContent=ordinary.length+excludedArchived;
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
      select(wanted&&tasks.some(x=>x.session_id===wanted)?wanted:firstSession.session_id,true,{explicitView:!!(wanted&&tasks.some(x=>x.session_id===wanted))})
    }else{
      renderList();
      showTask();
      if(selected&&!draft&&typeof refreshArchiveBinding==='function')void refreshArchiveBinding();
      if(!selected&&!draft&&!tasks.length&&messages?.firstElementChild?.classList?.contains?.('conv-loading-shell'))messages.replaceChildren(empty('请选择左侧任务'));
      const pendingSig=selectedOutboxSignature(current);
      const curSyncSig=selected&&!draft?(selected+'|'+(current?.content_stamp||'')+'|'+pendingSig):'';
      const syncSigChanged=!!(selected&&!draft&&((lastSelectedSyncSig.startsWith(selected+'|')&&lastSelectedSyncSig!==curSyncSig)
        ||(previousSelected&&selectedOutboxSignature(previousSelected)!==pendingSig)));
      lastSelectedSyncSig=curSyncSig;
      const cachedSel=selected&&typeof messageCache!=='undefined'&&typeof messageCache?.peek==='function'?messageCache.peek(selected):null;
      const cachedBehind=!!(cachedSel?.stamp&&current?.content_stamp&&cachedSel.stamp!==current.content_stamp);
      const previous=current&&previousStates.get(current.session_id);
      const statusChanged=!!(previous&&previous.status!==current.status);
      const generation=typeof selectionGeneration==='number'?selectionGeneration:null;
      if(selectedAuxSync?.id!==selected||selectedAuxSync?.epoch!==myEpoch||selectedAuxSync?.generation!==generation){
        // Selection already starts its own detail reads.
        const now=Date.now();
        selectedAuxSync={id:selected,epoch:myEpoch,generation,lastQuestionsAt:now,lastFollowupAt:now}
      }
      const questionsChanged=JSON.stringify(previousSelected?.pending_questions??[])
        !==JSON.stringify(current?.pending_questions??[]);
      const {isEffectiveRunning,behind,questions,followupActive}=selectedListSyncState(current,{
        cachedBehind,syncSigChanged,statusChanged,questionsChanged,selectedEventDirty,...selectedAuxSync,
      });
      const staleMin=current&&typeof runningStaleSeconds==='function'?Math.floor(runningStaleSeconds(current,Date.now(),typeof latestServerMessageMs==='function'?latestServerMessageMs(current):0)/60):0;
      const subSig=(isEffectiveRunning&&Array.isArray(current?.active_subagents)?current.active_subagents:[]).map(s=>(s?.id||'')+':'+(s?.name||'')+':'+(s?.summary||'')+':'+Math.floor(Number(s?.updated_at||0))).join('|');
      const curRunKey=selected?(selected+':'+isEffectiveRunning+':'+staleMin+':'+subSig):'';
      const staleLiveDom=!isEffectiveRunning&&(messageNodes?.has?.('live-thinking')||messageNodes?.has?.('live-subagents'));
      if(selected&&!draft&&outboxChanged)renderConversation();
      else if(selected&&(serverMessages.length||subSig||messageNodes?.has?.('live-subagents')||messageNodes?.has?.('live-thinking'))&&typeof lastSelectedRunning!=='undefined'&&((lastSelectedRunning&&lastSelectedRunning.startsWith(selected+':')&&lastSelectedRunning!==curRunKey)||(!lastSelectedRunning&&subSig&&!behind)||staleLiveDom))renderConversation();
      if(typeof lastSelectedRunning!=='undefined')lastSelectedRunning=curRunKey;
      const pullQuestions=selected&&!draft&&questions;
      const pullMessages=selected&&!draft&&shouldRefreshListedMessages(current,{behind,statusChanged,syncSigChanged});
      const pullFollowup=selected&&!draft&&followupActive;
      const now=Date.now();
      if(pullQuestions)selectedAuxSync.lastQuestionsAt=now;
      if(pullFollowup)selectedAuxSync.lastFollowupAt=now;
      await Promise.all([
        pullQuestions?refreshQuestions():null,
        pullMessages?refreshMessages():null,
        pullFollowup?refreshFollowup():null,
        current&&typeof Tatai!=='undefined'?Tatai.approvals?.syncSession?.(current,{hadEvent:selectedEventDirty}):null
      ]);
      if(staleComputer())return;
      showSync();
    }
    if(!staleComputer()&&!paused()){
      if(typeof flushPendingViewedSync==='function')flushPendingViewedSync();
      if(typeof settleStableSelectedViewIntent==='function')settleStableSelectedViewIntent(rawSessions.find(item=>item.session_id===selected));
      if(typeof syncSelectedViewedState==='function')syncSelectedViewedState();
      void prefetchConversations(completedChanges)
    }
  }catch(e){
    const st=sessionsSyncStates.get(sessionsSyncScopeKey());
    if(st&&st.loadingArchived){st.loadingArchived=false;if(typeof renderList==='function')renderList()}
    showRefreshError()
  }
}
