// Bridge between Tatai.computers and legacy UI state:
// concurrent background multi-device live sync + zero-flicker hot-swap with isolated per-computer snapshots.

const computerSnapshots=new Map();
const sessionNodeCachesByComputer=new Map();
const bgSyncEntries=new Map();
const MAX_BG_SYNC_COMPUTERS=3;
const BG_FRESH_MS=15000;
const BG_POLL_LIVE_MS=12000;
const BG_POLL_FALLBACK_MS=4000;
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
  const id=(typeof Tatai!=='undefined'&&Tatai.computers&&(
    (typeof Tatai.computers.cacheScopeId==='function'?Tatai.computers.cacheScopeId():'')
    ||(typeof Tatai.computers.activeId==='function'?Tatai.computers.activeId():'')
  ))||'';
  if(!id||id==='local')return '';
  return 'pc:'+id+':';
}

function summarizeTaskMetrics(listItems){
  const active=Array.isArray(listItems)?listItems.filter(t=>t&&!t.board_archived):[];
  const isPend=t=>typeof isTaskPending==='function'?isTaskPending(t):!!(t.needs_approval||Number(t.pending_approvals||0)>0||t.awaiting==='question'||(t.status==='running'&&t.needs_input));
  const pending=active.filter(isPend).length;
  const running=active.filter(t=>(t.status==='running'||t.status==='launching'||t.is_draft_creating)&&!isPend(t)).length;
  const unread=active.filter(t=>t.unread).length;
  const attention=active.filter(t=>!!(t.unread||t.needs_approval||Number(t.pending_approvals||0)>0||t.awaiting||t.needs_input)).length;
  return {total:active.length,running,unread,pending,attention};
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
    syncedAt:hydratedFromCache?0:Date.now(),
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
  const hasOwnedTasks=Array.isArray(tasks)&&(!tasksOwnerComputerId||!activeNow||tasksOwnerComputerId===activeNow);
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
  if(entry.kickTimer){clearTimeout(entry.kickTimer);entry.kickTimer=0;}
  if(entry.pollTimer){clearTimeout(entry.pollTimer);entry.pollTimer=0;}
  try{entry.es?.close?.();}catch(e){}
  entry.es=null;
  bgSyncEntries.delete(compId);
}

function stopAllBackgroundSync(){
  for(const id of [...bgSyncEntries.keys()])stopBackgroundSync(id);
}

async function prefetchBackgroundMessages(compId,transport,sessionList,snap){
  if(typeof messageCache==='undefined'||typeof messageCache?.saveFor!=='function')return;
  if(typeof document!=='undefined'&&document.visibilityState==='hidden')return;
  const isNowActive=()=>currentActiveComputerId()===compId;
  if(isNowActive())return;
  const visible=(Array.isArray(sessionList)?sessionList:[]).filter(t=>t&&t.session_id&&!t.board_archived);
  const scope=computerCacheScope(compId);
  await messageCache.syncSources?.(sessionList,scope);
  const priority=task=>{
    if(isActiveConversation(task)||messageCache.openedAt?.(task.session_id,scope))return 0;
    if(task.unread)return 1;
    return task.session_id===snap?.selected?2:3
  };
  const wanted=visible.sort((a,b)=>priority(a)-priority(b)).slice(0,2);
  let freeBudget=messageCache.freeSlots?.()??wanted.length;
  for(const task of wanted){
    if(isNowActive())break;
    const sid=task.session_id;
    const source=isActiveConversation(task)?'active':'prefetch';
    let cached=typeof messageCache.peekFor==='function'?messageCache.peekFor(compId,sid):null;
    const prefetchScope=source==='prefetch'&&!messageCache.openedAt?.(sid,scope)?null:undefined;
    const needsSlot=prefetchScope===null&&!cached;
    if(needsSlot&&freeBudget<=0)continue;
    const releaseSlot=needsSlot?messageCache.reservePrefetchSlot?.(prefetchScope):undefined;
    if(releaseSlot===null)continue;
    if(needsSlot)freeBudget--;
    try{
      if((!cached||cached.source!==effectiveMessageCacheSource(cached.source,source))&&typeof messageCache.loadFor==='function'){
        try{cached=await messageCache.loadFor(compId,sid,{source,prefetchScope})}catch(e){cached=null}
      }
      if(isNowActive())break;
      if(cached?.revision>=0&&task.content_stamp&&cached.stamp===task.content_stamp)continue;
      const old=Array.isArray(cached?.messages)?cached.messages:[];
      let url='/api/sessions/'+sid+'/messages';
      if(old.length){
        url+='?since='+old.length;
        if(cached?.revision>=0)url+='&rev='+encodeURIComponent(String(cached.revision));
        if(cached?.stamp)url+='&stamp='+encodeURIComponent(String(cached.stamp));
      }
      const res=await transport.request(url,{method:'GET',cache:'no-store'});
      if(!res?.ok)continue;
      let data=await res.json();
      let merged=typeof mergeMessages==='function'?mergeMessages(old,data):(data.messages||[]);
      if(merged===null&&old.length){
        const fullRes=await transport.request('/api/sessions/'+sid+'/messages',{method:'GET',cache:'no-store'});
        if(!fullRes?.ok)continue;
        data=await fullRes.json();
        merged=typeof mergeMessages==='function'?mergeMessages([],data):(data.messages||[]);
      }
      if(isNowActive())break;
      if(Array.isArray(merged)){
        messageCache.saveFor(compId,sid,merged,data.revision,data.stamp??task.content_stamp??null,{source,prefetchScope});
      }
    }catch(e){}finally{releaseSlot?.()}
  }
}

async function syncBackgroundComputer(compId){
  const entry=bgSyncEntries.get(compId);
  if(!entry||entry.stopped)return;
  if(entry.busy){entry.again=true;return;}
  if(typeof document!=='undefined'&&document.visibilityState==='hidden')return;
  const activeIdNow=typeof Tatai!=='undefined'&&Tatai.computers?.activeId?.();
  if(activeIdNow===compId){stopBackgroundSync(compId);return;}
  const transport=typeof Tatai!=='undefined'&&typeof Tatai.computers?.transportFor==='function'?Tatai.computers.transportFor(compId):null;
  if(!transport)return;

  entry.busy=true;
  try{
    do{
      entry.again=false;
      if(entry.stopped||Tatai.computers?.activeId?.()===compId||Tatai.computers?.transportFor?.(compId)!==transport)break;
      const startedAt=Date.now();
      const res=await transport.request('/api/sessions',{method:'GET',cache:'no-store'});
      if(!res?.ok||entry.stopped||Tatai.computers?.activeId?.()===compId||Tatai.computers?.transportFor?.(compId)!==transport)break;
      const data=await res.json();
      if(!data||!Array.isArray(data.sessions)||entry.stopped||Tatai.computers?.activeId?.()===compId||Tatai.computers?.transportFor?.(compId)!==transport)break;

      const prev=computerSnapshots.get(compId);
      const sessions=data.sessions;
      const compScope=computerCacheScope(compId);
      let visible=typeof applySessionListOverrides==='function'
        ?applySessionListOverrides(sessions,{scope:compScope,startedAt})
        :sessions;
      if(typeof applyPendingNewSessions==='function'){
        visible=applyPendingNewSessions(visible,{scope:compScope,authoritative:true});
      }
      const metrics=summarizeTaskMetrics(visible);
      const nextSelected=prev?.selected&&visible.some(x=>x&&x.session_id===prev.selected)
        ?prev.selected
        :(visible.find(x=>x&&!x.board_archived)?.session_id||visible[0]?.session_id||null);
      const visibleById=new Map(visible.map(task=>[task.session_id,task]));
      const snapshotTasks=sessions.map(task=>visibleById.get(task.session_id)||task);
      const confirmed=typeof archiveSnapshotTasks==='function'
        ?archiveSnapshotTasks(snapshotTasks,compScope):snapshotTasks.map(task=>({...task}));
      const nextSnap={
        ...(prev||{}),
        tasks:confirmed,
        selected:nextSelected,
        hostFilter:prev?.hostFilter||'all',
        statusFilter:prev?.statusFilter||'all',
        taskSearchQuery:prev?.taskSearchQuery||'',
        listScrollTop:prev?.listScrollTop||0,
        antigravityStatus:data.antigravity||prev?.antigravityStatus||null,
        installedHosts:data.installed_hosts||prev?.installedHosts||null,
        modelCatalog:Array.isArray(prev?.modelCatalog)?prev.modelCatalog:[],
        runningCount:metrics.running,
        unreadCount:metrics.unread,
        totalCount:metrics.total,
        hydratedFromCache:false,
        savedAt:prev?.savedAt||Date.now(),
        syncedAt:Date.now(),
      };
      computerSnapshots.set(compId,nextSnap);
      if(typeof boardSnapshotCache!=='undefined'&&boardSnapshotCache&&typeof boardSnapshotCache.save==='function'&&typeof computerCacheScope==='function'){
        boardSnapshotCache.save(compScope,{tasks:confirmed,selected:nextSelected,installedHosts:data.installed_hosts||null});
      }
      if(typeof Tatai!=='undefined'&&typeof Tatai.computers?.reportMetrics==='function'){
        Tatai.computers.reportMetrics(compId,metrics);
      }
      if(data.ui_preferences&&typeof Tatai!=='undefined'&&typeof Tatai.computers?.syncPreferences==='function'){
        Tatai.computers.syncPreferences(data.ui_preferences,compId);
      }
      await prefetchBackgroundMessages(compId,transport,sessions,nextSnap);
      if(!nextSnap.modelCatalog.length&&!entry.modelsLoaded){
        entry.modelsLoaded=true;
        try{
          const mres=await transport.request('/api/models',{method:'GET',cache:'no-store'});
          if(mres?.ok){
            const mdata=await mres.json();
            const curSnap=computerSnapshots.get(compId);
            if(curSnap&&Array.isArray(mdata?.models))curSnap.modelCatalog=mdata.models;
          }
        }catch(e){}
      }
    }while(entry.again&&!entry.stopped);
  }catch(e){
    // background sync is strictly best-effort
  }finally{
    entry.busy=false;
  }
}

function scheduleBgPoll(compId){
  const entry=bgSyncEntries.get(compId);
  if(!entry||entry.stopped)return;
  if(entry.pollTimer)clearTimeout(entry.pollTimer);
  const delay=entry.live?BG_POLL_LIVE_MS:BG_POLL_FALLBACK_MS;
  entry.pollTimer=setTimeout(()=>{
    entry.pollTimer=0;
    if(entry.stopped)return;
    Promise.resolve(syncBackgroundComputer(compId)).finally(()=>scheduleBgPoll(compId));
  },delay);
}

function kickBgSync(compId){
  const entry=bgSyncEntries.get(compId);
  if(!entry||entry.stopped)return;
  if(entry.kickTimer)clearTimeout(entry.kickTimer);
  entry.kickTimer=setTimeout(()=>{
    entry.kickTimer=0;
    syncBackgroundComputer(compId);
  },180);
}

function connectBackgroundEvents(compId){
  const entry=bgSyncEntries.get(compId);
  if(!entry||entry.stopped)return;
  const transport=typeof Tatai!=='undefined'&&typeof Tatai.computers?.transportFor==='function'?Tatai.computers.transportFor(compId):null;
  if(!transport||typeof transport.canStream!=='function'||!transport.canStream())return;
  if(entry.es&&entry.es.readyState!==2)return;
  try{
    entry.es?.close?.();
    let last=null,missed=false;
    const es=entry.es=transport.events('/api/events');
    es.onmessage=e=>{
      if(entry.stopped)return;
      const wasLive=entry.live;
      entry.live=true;
      if((last!==null&&e.data!==last)||missed)kickBgSync(compId);
      missed=false;
      last=e.data;
      if(!wasLive)scheduleBgPoll(compId);
    };
    es.onerror=()=>{
      if(entry.stopped)return;
      if(entry.live){entry.live=false;scheduleBgPoll(compId);}
      missed=true;
    };
  }catch(e){
    entry.live=false;
  }
}

function ensureBackgroundSync(compId){
  if(!compId||bgSyncEntries.has(compId))return;
  const entry={
    id:compId,
    es:null,
    live:false,
    busy:false,
    again:false,
    stopped:false,
    modelsLoaded:false,
    kickTimer:0,
    pollTimer:0,
  };
  bgSyncEntries.set(compId,entry);
  connectBackgroundEvents(compId);
  syncBackgroundComputer(compId);
  scheduleBgPoll(compId);
}

function reconcileBackgroundSync(computers,currentActiveId){
  if(typeof Tatai==='undefined'||!Tatai.computers||typeof Tatai.computers.transportFor!=='function')return;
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
  const prevId=detail.prevId,nextId=detail.id;
  if(prevId&&prevId!==nextId){
    if(selected&&(!tasksOwnerComputerId||tasksOwnerComputerId===prevId))promptDrafts.save(selected,$('prompt')?.value||'');
    if(!tasksOwnerComputerId||tasksOwnerComputerId===prevId)saveComputerNodeCaches(prevId);
    captureComputerSnapshot(prevId);
  }
  computerSwitchGen++;
  const epoch=currentComputerEpoch();

  // Hand off live background sync: nextId becomes foreground, prevId moves into live background sync.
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
  if(typeof draft!=='undefined'&&draft&&typeof endDraft==='function')endDraft();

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
        syncedAt:0,
      };
    }
  }
  const targetScope=activeComputerScope();
  let cachedTasks=snap?.tasks.map(t=>({...t}))||[];
  if(typeof applySessionListOverrides==='function')cachedTasks=applySessionListOverrides(cachedTasks,{scope:targetScope,authoritative:false});
  if(typeof applyPendingNewSessions==='function')cachedTasks=applyPendingNewSessions(cachedTasks,{scope:targetScope,authoritative:false});
  const hasWarmSnap=Boolean(snap||cachedTasks.length);
  const isFreshSnap=Boolean(snap&&snap.syncedAt>0&&(Date.now()-snap.syncedAt)<BG_FRESH_MS);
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
    if(wanted&&matchMedia('(min-width:761px)').matches){
      select(wanted,false,{skipNetworkIfFresh:isFreshSnap});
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
    select(null,false);
    const targetName=detail.next?.name||'远程电脑';
    if(typeof loadingListNode==='function')list.replaceChildren(loadingListNode('正在连接「'+targetName+'」…'));
    else renderComputerLoadingSkeleton();
    const loadingView=typeof loadingConversationNode==='function'?loadingConversationNode('正在连接「'+targetName+'」并加载会话…'):empty('正在连接「'+targetName+'」并读取会话…');
    messages.replaceChildren(loadingView);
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
  schedulePoll();
  if(!isFreshSnap){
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
      for(const id of bgSyncEntries.keys()){
        connectBackgroundEvents(id);
        kickBgSync(id);
      }
      if(typeof loadTeamCatalog==='function'&&!(typeof isShareGuest==='function'&&isShareGuest()))loadTeamCatalog(true);
    }
  });
}

if(typeof addEventListener==='function'){
  addEventListener('pagehide',event=>{
    if(!event?.persisted)stopAllBackgroundSync();
  });
}
