// Bridge between Tatai.computers and legacy UI state:
// lightweight background metrics and hot-swap with isolated per-computer snapshots.

const computerSnapshots=new Map();
const sessionNodeCachesByComputer=new Map();
const bgSyncEntries=new Map();
const MAX_BG_SYNC_COMPUTERS=3;
const BG_POLL_INTERVAL_MS=60000;
const MAX_NODE_CACHE_COMPUTERS=4;
let computerSwitchTimer=0;
let computerSwitchGen=0;
let tasksOwnerComputerId='';

function currentActiveComputerId(){
  return (typeof Tatai!=='undefined'&&Tatai.computers&&typeof Tatai.computers.activeId==='function'?Tatai.computers.activeId():'')||'';
}

function currentComputerEpoch(){
  return computerSwitchGen+':'+currentActiveComputerId();
}

function isCurrentComputerEpoch(epoch){
  const cur=currentComputerEpoch();
  if(epoch===cur)return true;
  if(epoch==='0:'&&computerSwitchGen===0)return true;
  return false;
}

function markTasksOwnedByActiveComputer(){
  tasksOwnerComputerId=currentActiveComputerId();
}

function activeComputerScope(){
  if(activeComputerScope.draftOverride!==undefined)return activeComputerScope.draftOverride;
  const id=(typeof Tatai!=='undefined'&&Tatai.computers&&(
    (typeof Tatai.computers.cacheScopeId==='function'?Tatai.computers.cacheScopeId():'')
    ||(typeof Tatai.computers.activeId==='function'?Tatai.computers.activeId():'')
  ))||'';
  if(!id||id==='local')return '';
  return 'pc:'+id+':';
}

function summarizeTaskMetrics(listItems){
  const active=Array.isArray(listItems)?listItems.filter(t=>t&&!t.board_archived):[];
  const isPend=t=>typeof isTaskPending==='function'?isTaskPending(t):!!(
    (t.team?.enabled&&t.team.status!=='running'&&t.team.final_gate_state?.status==='fuse_warning')
    ||t.needs_approval||Number(t.pending_approvals||0)>0||t.awaiting==='question'||(t.status==='running'&&t.needs_input)
  );
  const pending=active.filter(isPend).length;
  const running=active.filter(t=>{
    if(typeof isRunningListTask==='function')return isRunningListTask(t);
    if(isPend(t))return false;
    if(t.status==='running'||t.status==='launching'||t.is_draft_creating)return true;
    if(Array.isArray(t.async_watches)&&t.async_watches.some(watch=>watch?.status==='active'))return true;
    const gateErrorCleared=t.team?.final_gate_state?.status==='accepted'
      &&String(t.last_error||'').startsWith('终验门禁熔断，待人工裁决。');
    if(t.last_error&&!gateErrorCleared)return false;
    const callback=t.deploy_callback||t.worktree?.deploy_callback;
    return t.handoff_report_pending===true||t.worktree_deploy_running===true||t.worktree_conflict_running===true
      ||(t.team?.status!=='running'&&(callback?.state==='pending'||(
        callback?.state==='armed'&&['merging','queued','started','deferred_waiting'].includes(callback.batch_state)
      )));
  }).length;
  const unread=active.filter(t=>t.unread).length;
  const attention=active.filter(t=>!!(t.unread||t.needs_approval||Number(t.pending_approvals||0)>0||t.awaiting||t.needs_input)).length;
  return {total:active.length,running,unread,pending,attention};
}

function summarizeComputerCounts(data){
  const unread=data.unread_count??0;
  const pending=data.pending_count??data.needs_action_count??0;
  return {
    total:data.total_count??0,running:data.active_running_count??data.running_count??0,
    unread,pending,attention:data.attention_count??unread+pending
  };
}

function captureComputerSnapshot(compId){
  if(!compId)return;
  if(tasksOwnerComputerId&&tasksOwnerComputerId!==compId)return;
  if(!tasksOwnerComputerId&&(!Array.isArray(tasks)||!tasks.length))return;
  const prevSnap=computerSnapshots.get(compId);
  const confirmedTasks=typeof teamGateSnapshotTasks==='function'?teamGateSnapshotTasks(tasks):tasks;
  const realTasks=confirmedTasks.filter(task=>!task.is_draft_creating);
  const scope=computerCacheScope(compId);
  // A cached view is not proof that the server has confirmed a newly created session.
  const pendingIds=typeof pendingNewSessions!=='undefined'
    ?new Set([...pendingNewSessions.values()].filter(entry=>entry.scope===scope).map(entry=>entry.threadId))
    :new Set();
  const snapshotTasks=realTasks.filter(task=>!pendingIds.has(task.session_id));
  const metrics=summarizeTaskMetrics(snapshotTasks);
  const hydratedFromCache=typeof tasksHydratedFromCache==='boolean'&&tasksHydratedFromCache;
  computerSnapshots.set(compId,{
    ...(prevSnap||{}),
    tasks:typeof archiveSnapshotTasks==='function'?archiveSnapshotTasks(snapshotTasks,scope):snapshotTasks.map(t=>({...t})),
    selected:selected||null,
    hostFilter:typeof hostFilter!=='undefined'?hostFilter:'all',
    statusFilter:typeof statusFilter!=='undefined'?statusFilter:'all',
    taskSearchQuery:typeof taskSearchQuery!=='undefined'?taskSearchQuery:'',
    listScrollTop:list?.scrollTop||0,
    antigravityStatus:antigravityStatus||null,
    installedHosts:typeof quotaInstalledHosts!=='undefined'&&quotaInstalledHosts?{...quotaInstalledHosts}:(prevSnap?.installedHosts||null),
    modelCatalog:Array.isArray(modelCatalog)?[...modelCatalog]:[],
    runningCount:metrics.running,
    unreadCount:metrics.unread,
    totalCount:metrics.total,
    hydratedFromCache,
    savedAt:Date.now(),
  });
}

function saveComputerNodeCaches(compId){
  if(!compId||typeof sessionNodeCaches==='undefined')return;
  if(selected&&typeof messageNodes!=='undefined'&&messageNodes.size){
    sessionNodeCaches.delete(selected);
    sessionNodeCaches.set(selected,{entries:new Map(messageNodes),labelProvider:messageNodes.labelProvider});
    const limit=typeof SESSION_NODE_CACHE_LIMIT==='number'?SESSION_NODE_CACHE_LIMIT:8;
    while(sessionNodeCaches.size>limit)sessionNodeCaches.delete(sessionNodeCaches.keys().next().value);
  }
  sessionNodeCachesByComputer.delete(compId);
  if(sessionNodeCaches.size){
    sessionNodeCachesByComputer.set(compId,new Map(sessionNodeCaches));
    while(sessionNodeCachesByComputer.size>MAX_NODE_CACHE_COMPUTERS){
      sessionNodeCachesByComputer.delete(sessionNodeCachesByComputer.keys().next().value);
    }
  }
}

function restoreComputerNodeCaches(compId){
  if(typeof sessionNodeCaches==='undefined')return;
  sessionNodeCaches.clear();
  const saved=compId?sessionNodeCachesByComputer.get(compId):null;
  if(!saved)return;
  sessionNodeCachesByComputer.delete(compId);
  sessionNodeCachesByComputer.set(compId,saved);
  for(const [k,v] of saved){
    sessionNodeCaches.set(k,v);
  }
}

function renderComputerLoadingSkeleton(){
  if(!list||typeof document==='undefined'||typeof document.createElement!=='function')return;
  const wrap=document.createElement('div');
  wrap.className='computer-skeleton-list';
  for(let i=0;i<5;i++){
    const row=document.createElement('div');
    row.className='computer-skeleton-row';
    const l1=document.createElement('div');
    l1.className='computer-skeleton-line is-title';
    const l2=document.createElement('div');
    l2.className='computer-skeleton-line is-meta';
    row.append(l1,l2);
    wrap.append(row);
  }
  list.replaceChildren(wrap);
}

function syncTabBadgeTotal(){
  if(typeof Tatai==='undefined'||!Tatai.tabBadge)return;
  const compList=typeof Tatai.computers?.list==='function'?Tatai.computers.list():null;
  const activeNow=currentActiveComputerId();
  const useTasks=globalThis.document?.visibilityState!=='hidden';
  const hasOwnedTasks=useTasks&&Array.isArray(tasks)&&(!tasksOwnerComputerId||!activeNow||tasksOwnerComputerId===activeNow);
  if(Array.isArray(compList)&&compList.length&&typeof Tatai.tabBadge.syncFromComputers==='function'){
    Tatai.tabBadge.syncFromComputers(compList,activeNow,hasOwnedTasks?tasks:null);
    return;
  }
  if(hasOwnedTasks&&typeof Tatai.tabBadge.syncFromTasks==='function'){
    Tatai.tabBadge.syncFromTasks(tasks);
  }
}

function syncActiveComputerMetrics(){
  if(typeof Tatai==='undefined'||!Tatai.computers||typeof Tatai.computers.reportActiveMetrics!=='function')return;
  if(!Array.isArray(tasks))return;
  const activeNow=currentActiveComputerId();
  if(tasksOwnerComputerId&&activeNow&&tasksOwnerComputerId!==activeNow)return;
  Tatai.computers.reportActiveMetrics(summarizeTaskMetrics(tasks));
  syncTabBadgeTotal();
}

function stopBackgroundSync(compId){
  const entry=bgSyncEntries.get(compId);
  if(!entry)return;
  entry.stopped=true;
  if(entry.pollTimer){clearTimeout(entry.pollTimer);entry.pollTimer=0;}
  entry.abort?.abort();
  bgSyncEntries.delete(compId);
}

function stopAllBackgroundSync(){
  for(const id of [...bgSyncEntries.keys()])stopBackgroundSync(id);
}

async function syncBackgroundComputer(compId){
  const entry=bgSyncEntries.get(compId);
  if(!entry||entry.stopped||entry.busy||globalThis.document?.visibilityState==='hidden')return;
  const computers=Tatai.computers;
  if(computers.activeId?.()===compId){stopBackgroundSync(compId);return;}
  const transport=computers.transportFor(compId);
  if(!transport)return;

  const current=()=>!entry.stopped&&globalThis.document?.visibilityState!=='hidden'&&
    computers.activeId?.()!==compId&&computers.transportFor(compId)===transport;
  entry.busy=true;
  try{
    if(typeof computers.syncBackgroundMetrics==='function'){
      await computers.syncBackgroundMetrics(compId,{force:false});
      return;
    }

    const controller=typeof AbortController==='function'?new AbortController():null;
    entry.abort=controller;
    const options={method:'GET',cache:'no-store'};
    if(controller)options.signal=controller.signal;
    let res=await transport.request('/api/summary',options);
    if(!current())return;
    const legacy=res?.status===404||res?.status===403;
    if(legacy)res=await transport.request('/api/sessions',options);
    if(!res?.ok||!current())return;
    const data=await res.json();
    if(!data||!current()||(legacy&&!Array.isArray(data.sessions)))return;
    computers.reportMetrics?.(compId,legacy?summarizeTaskMetrics(data.sessions):summarizeComputerCounts(data));
  }catch(e){
    // Background metrics are best effort.
  }finally{
    entry.busy=false;
    entry.abort=null;
  }
}

function scheduleBgPoll(compId){
  const entry=bgSyncEntries.get(compId);
  if(!entry||entry.stopped||globalThis.document?.visibilityState==='hidden')return;
  entry.pollTimer=setTimeout(async()=>{
    entry.pollTimer=0;
    await syncBackgroundComputer(compId);
    if(bgSyncEntries.get(compId)===entry)scheduleBgPoll(compId);
  },BG_POLL_INTERVAL_MS);
}

function ensureBackgroundSync(compId){
  if(!compId||bgSyncEntries.has(compId))return;
  bgSyncEntries.set(compId,{busy:false,stopped:false,abort:null,pollTimer:0});
  syncBackgroundComputer(compId);
  // The relay pool already polls all warm peers on its own timer.
  if(typeof Tatai.computers.syncBackgroundMetrics!=='function')scheduleBgPoll(compId);
}

function reconcileBackgroundSync(computers,currentActiveId){
  if(globalThis.document?.visibilityState==='hidden'||typeof Tatai==='undefined'||!Tatai.computers||typeof Tatai.computers.transportFor!=='function')return;
  const activeIdNow=currentActiveId||Tatai.computers.activeId?.()||'';
  const items=Array.isArray(computers)?computers:(Tatai.computers.list?.()||[]);
  const desired=new Set();
  for(const item of items){
    if(!item||!item.id||item.id===activeIdNow)continue;
    if(item.state!=='connected')continue;
    if(desired.size>=MAX_BG_SYNC_COMPUTERS)break;
    desired.add(item.id);
  }
  for(const existingId of [...bgSyncEntries.keys()]){
    if(!desired.has(existingId))stopBackgroundSync(existingId);
  }
  for(const targetId of desired){
    ensureBackgroundSync(targetId);
  }
}

function handleComputerSwitched(detail){
  if(!detail)return;
  if(typeof closeTeamMentionPopover==='function')closeTeamMentionPopover();
  const prevId=detail.prevId,nextId=detail.id;
  const urlTarget=typeof consumePendingUrlTarget==='function'?consumePendingUrlTarget(nextId):null;
  const targetSessionId=urlTarget?.sessionId||null;
  if(!urlTarget&&typeof cancelPendingUrlPeer==='function')cancelPendingUrlPeer();
  if(prevId&&prevId!==nextId){
    if(selected&&(!tasksOwnerComputerId||tasksOwnerComputerId===prevId))promptDrafts.save(selected,$('prompt')?.value||'');
    if(!tasksOwnerComputerId||tasksOwnerComputerId===prevId)saveComputerNodeCaches(prevId);
    captureComputerSnapshot(prevId);
  }
  computerSwitchGen++;
  const epoch=currentComputerEpoch();

  // The new active computer no longer needs background summary polling.
  stopBackgroundSync(nextId);

  // Cancel all in-flight streams, timers, and transient overlays from the previous computer.
  clearTimeout(pollTimer);pollTimer=null;
  clearTimeout(kickTimer);kickTimer=null;
  if(typeof claudeUsageRetryTimer!=='undefined'&&claudeUsageRetryTimer){clearTimeout(claudeUsageRetryTimer);claudeUsageRetryTimer=0}
  if(typeof agyUsageRetryTimer!=='undefined'&&agyUsageRetryTimer){clearTimeout(agyUsageRetryTimer);agyUsageRetryTimer=0}
  if(typeof stopLiveTurnTimer==='function')stopLiveTurnTimer();
  try{eventSource?.close?.()}catch(e){}
  eventSource=null;
  liveEvents=false;
  messagesAbort?.abort?.();
  if(typeof abortArchiveBindingFetch==='function')abortArchiveBindingFetch();
  if(typeof clearArchiveBindings==='function')clearArchiveBindings();
  if(typeof abortFollowupFetch==='function')abortFollowupFetch();
  if(typeof abortConfirmationFetch==='function')abortConfirmationFetch();
  messagesAbort=null;
  messagesBusy=null;
  messagesAgain=false;
  refreshBusy=null;
  refreshAgain=false;
  syncFailed=false;
  if(typeof clearSyncRetry==='function')clearSyncRetry();
  staleSince=0;
  shownStamp=null;
  lastSelectedSyncSig='';
  lastSelectedRunning=null;
  if(typeof closeTransientOverlays==='function')closeTransientOverlays();
  if(typeof closeChatSearch==='function')closeChatSearch(false);
  if(typeof cancelTitleEdit==='function')cancelTitleEdit(false);
  if(typeof cancelRowTitleEdit==='function')cancelRowTitleEdit(false);
  if(typeof Tatai!=='undefined'&&Tatai.settings?.isOpen?.())Tatai.settings.close();
  if(typeof Tatai!=='undefined'&&Tatai.health?.isOpen?.())Tatai.health.close();
  if(typeof draft!=='undefined'&&draft&&typeof endDraft==='function'){
    endDraft();
    if($('prompt'))$('prompt').value='';
    if(typeof pendingPhotos!=='undefined')pendingPhotos=[];
    if(typeof switchPendingPhotos==='function')switchPendingPhotos(null,null);
  }
  if(typeof hydrateOpenDrafts==='function')hydrateOpenDrafts();
  if(typeof renderDraftDock==='function')renderDraftDock();

  // Isolate per-computer DOM node caches so previous computer's bubbles/blob URLs never bleed over.
  selectionGeneration++;
  if(typeof cancelConversationLoading==='function')cancelConversationLoading();
  messageNodes.clear();
  delete messageNodes.labelProvider;
  restoreComputerNodeCaches(nextId);
  confirmationBySession.clear();
  optimisticBySession.clear();
  if(typeof queuedMessages!=='undefined')queuedMessages=[];
  if(typeof queuedEditingId!=='undefined')queuedEditingId=null;
  if(typeof queuedBusyId!=='undefined')queuedBusyId=null;

  let snap=computerSnapshots.get(nextId);
  if(!snap&&nextId&&typeof boardSnapshotCache!=='undefined'&&boardSnapshotCache&&typeof boardSnapshotCache.load==='function'&&typeof computerCacheScope==='function'){
    const persisted=boardSnapshotCache.load(computerCacheScope(nextId));
    if(persisted&&Array.isArray(persisted.tasks)&&persisted.tasks.length){
      snap={
        tasks:persisted.tasks,
        selected:persisted.selected,
        installedHosts:persisted.installedHosts,
        hostFilter:'all',
        statusFilter:'all',
        taskSearchQuery:'',
        listScrollTop:0,
        antigravityStatus:null,
        modelCatalog:[],
        hydratedFromCache:true,
        savedAt:persisted.savedAt||0,
      };
    }
  }
  const targetScope=activeComputerScope();
  let cachedTasks=snap?.tasks.map(t=>({...t}))||[];
  if(typeof applySessionListOverrides==='function')cachedTasks=applySessionListOverrides(cachedTasks,{scope:targetScope,authoritative:false});
  if(typeof applyPendingNewSessions==='function')cachedTasks=applyPendingNewSessions(cachedTasks,{scope:targetScope,authoritative:false});
  const hasWarmSnap=Boolean(snap||cachedTasks.length);
  const shellEl=$('shell');
  clearTimeout(computerSwitchTimer);
  if(shellEl){
    if(hasWarmSnap){
      shellEl.classList?.remove?.('is-computer-switching');
    }else{
      shellEl.classList?.add?.('is-computer-switching');
      computerSwitchTimer=setTimeout(()=>{shellEl.classList?.remove?.('is-computer-switching')},1200);
    }
  }

  globalThis.Tatai?.quotaUsage?.close();
  if(hasWarmSnap){
    tasks=cachedTasks;
    if(typeof tasksHydratedFromCache==='boolean')tasksHydratedFromCache=!!snap?.hydratedFromCache;
    tasksOwnerComputerId=nextId;
    antigravityStatus=snap?.antigravityStatus||null;
    if(typeof resetQuotaVisibilityState==='function')resetQuotaVisibilityState(snap?.installedHosts||null);
    modelCatalog=Array.isArray(snap?.modelCatalog)?[...snap.modelCatalog]:[];
    globalThis.modelCatalog=modelCatalog;
    hostFilter=snap?.hostFilter||'all';
    statusFilter=snap?.statusFilter||'all';
    showArchived=statusFilter==='archived';
    taskSearchQuery=snap?.taskSearchQuery||'';
    const searchInput=$('task-search');
    if(searchInput)searchInput.value=taskSearchQuery;
    const clearBtn=$('task-search-clear');
    if(clearBtn)clearBtn.hidden=!taskSearchQuery.trim();
    const searchWrap=$('sidebar-search');
    if(searchWrap)searchWrap.hidden=!taskSearchQuery.trim();
    const searchToggle=$('task-search-toggle');
    if(searchToggle){
      searchToggle.setAttribute('aria-expanded',String(!!taskSearchQuery.trim()));
      searchToggle.classList?.toggle?.('is-open',!!taskSearchQuery.trim());
      searchToggle.classList?.toggle?.('has-query',!!taskSearchQuery.trim());
    }
    const totalEl=$('total'),runEl=$('running');
    const ordinary=tasks.filter(task=>task.is_repo_integrator!==true);
    if(totalEl)totalEl.textContent=String(ordinary.length);
    if(runEl)runEl.textContent=String(ordinary.filter(x=>x.status==='running'||x.status==='launching'||x.is_draft_creating).length);
    selected=null;
    listSignature='';
    renderList();
    if(list&&snap?.listScrollTop)list.scrollTop=snap.listScrollTop;
    const realTasks=tasks.filter(task=>!task.is_draft_creating);
    const wanted=snap?.selected&&realTasks.some(x=>x.session_id===snap.selected)?snap.selected:(realTasks.find(x=>!x.board_archived)?.session_id||realTasks[0]?.session_id||null);
    if(targetSessionId){
      select(targetSessionId,true);
    }else if(wanted&&matchMedia('(min-width:761px)').matches){
      select(wanted,false,{skipNetworkIfFresh:true});
    }else{
      select(null,false);
    }
  }else{
    tasks=[];
    tasksOwnerComputerId='';
    if(typeof initialTasksLoaded==='boolean')initialTasksLoaded=false;
    if(typeof tasksHydratedFromCache==='boolean')tasksHydratedFromCache=false;
    antigravityStatus=null;
    if(typeof resetQuotaVisibilityState==='function')resetQuotaVisibilityState(null);
    modelCatalog=[];
    hostFilter='all';
    statusFilter='all';
    showArchived=false;
    taskSearchQuery='';
    const searchInput=$('task-search');
    if(searchInput)searchInput.value='';
    const clearBtn=$('task-search-clear');
    if(clearBtn)clearBtn.hidden=true;
    const searchWrap=$('sidebar-search');
    if(searchWrap)searchWrap.hidden=true;
    const searchToggle=$('task-search-toggle');
    if(searchToggle){
      searchToggle.setAttribute('aria-expanded','false');
      searchToggle.classList?.remove?.('is-open','has-query');
    }
    const targetName=detail.next?.name||'远程电脑';
    if(targetSessionId){
      select(targetSessionId,true);
      if(typeof loadingListNode==='function')list.replaceChildren(loadingListNode('正在连接「'+targetName+'」…'));
      else renderComputerLoadingSkeleton();
    }else{
      select(null,false);
      if(typeof loadingListNode==='function')list.replaceChildren(loadingListNode('正在连接「'+targetName+'」…'));
      else renderComputerLoadingSkeleton();
      const loadingView=typeof loadingConversationNode==='function'?loadingConversationNode('正在连接「'+targetName+'」并加载会话…'):empty('正在连接「'+targetName+'」并读取会话…');
      messages.replaceChildren(loadingView);
    }
  }
  if(typeof syncUrlForActiveComputer==='function'){
    syncUrlForActiveComputer({
      taskId:targetSessionId||selected,
      preserveTaskPath:Boolean(targetSessionId),
      peerOverride:detail.next||nextId,
    });
  }

  // Keep connection indicator calm when switching to a background-synced computer.
  const connEl=$('connection');
  if(connEl){
    if(hasWarmSnap){
      const okLabel=typeof uiText==='function'?uiText('sidebar.connected','看板服务已连接'):'看板服务已连接';
      connEl.textContent=okLabel;
      connEl.title=okLabel;
      connEl.className='connection';
      if(typeof Tatai!=='undefined'&&Tatai.tabBadge&&typeof Tatai.tabBadge.setConnectionStatus==='function')Tatai.tabBadge.setConnectionStatus('online');
    }else{
      connEl.textContent='正在同步「'+(detail.next?.name||'电脑')+'」…';
      connEl.className='connection loading';
      if(typeof Tatai!=='undefined'&&Tatai.tabBadge&&typeof Tatai.tabBadge.setConnectionStatus==='function')Tatai.tabBadge.setConnectionStatus('loading');
    }
  }

  connectEvents();
  if(typeof renderSessionRefBar==='function')renderSessionRefBar();
  schedulePoll();
  if(globalThis.document?.visibilityState!=='hidden'){
    Promise.resolve(refresh()).finally(()=>{
      if(!isCurrentComputerEpoch(epoch))return;
      clearTimeout(computerSwitchTimer);
      $('shell')?.classList?.remove?.('is-computer-switching');
    });
  }
  if(!modelCatalog.length)loadModels();
  if(typeof resetTeamCatalogForActiveComputer==='function')resetTeamCatalogForActiveComputer();
  if(typeof loadTeamCatalog==='function')loadTeamCatalog(true);
  loadUsageLimits();
  if(typeof loadAidenUsage==='function')loadAidenUsage();
  loadClaudeUsage();
  loadAntigravityUsage();
  Tatai.approvals?.loadPermissions?.({force:true});
  Tatai.health?.refreshSummary?.();
  reconcileBackgroundSync(Tatai.computers?.list?.(),nextId);
}

if(typeof Tatai!=='undefined'&&Tatai.computers){
  if(typeof Tatai.computers.subscribeSwitch==='function'){
    Tatai.computers.subscribeSwitch(handleComputerSwitched);
  }
  if(typeof Tatai.computers.subscribe==='function'){
    Tatai.computers.subscribe((computers,activeIdNow)=>{
      reconcileBackgroundSync(computers,activeIdNow);
      syncTabBadgeTotal();
    });
    reconcileBackgroundSync(Tatai.computers.list?.(),Tatai.computers.activeId?.());
    syncTabBadgeTotal();
  }
}

if(typeof document!=='undefined'&&typeof document.addEventListener==='function'){
  document.addEventListener('visibilitychange',()=>{
    if(document.visibilityState==='visible'){
      reconcileBackgroundSync();
      if(typeof loadTeamCatalog==='function'&&!(typeof isShareGuest==='function'&&isShareGuest()))loadTeamCatalog(true);
    }else if(document.visibilityState==='hidden'){
      stopAllBackgroundSync();
    }
  });
}

if(typeof addEventListener==='function'){
  addEventListener('pagehide',stopAllBackgroundSync);
  addEventListener('pageshow',event=>{
    if(event?.persisted)reconcileBackgroundSync();
  });
}
