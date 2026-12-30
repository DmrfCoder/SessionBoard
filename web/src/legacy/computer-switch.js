// Bridge between Tatai.computers and legacy UI state:
// Background list and conversation mirrors with isolated per-computer snapshots.

const computerSnapshots=new Map();
const sessionNodeCachesByComputer=new Map();
const bgSyncEntries=new Map();
const latestMirrorTokens=new Map();
const localBackgroundRequests=new Set();
const MAX_BG_SYNC_COMPUTERS=8;
const MAX_COMPUTER_SNAPSHOTS=MAX_BG_SYNC_COMPUTERS+1;
const BG_POLL_INTERVAL_MS=60000;
const LOCAL_BG_REQUEST_LIMIT=3;
const MAX_BG_FOCUS_TASKS=10;
const MAX_NODE_CACHE_COMPUTERS=8;
let computerSwitchTimer=0;
let computerSwitchGen=0;
let tasksOwnerComputerId='';
let reconciledActiveComputerId='';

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

function saveComputerSnapshot(compId,snapshot){
  computerSnapshots.delete(compId);
  computerSnapshots.set(compId,snapshot);
  while(computerSnapshots.size>MAX_COMPUTER_SNAPSHOTS){
    const activeId=currentActiveComputerId();
    const evict=[...computerSnapshots.keys()].find(id=>id!==activeId);
    computerSnapshots.delete(evict);
  }
}

function persistedComputerSnapshot(compId){
  if(typeof boardSnapshotCache==='undefined'||typeof computerCacheScope!=='function')return null;
  const cached=boardSnapshotCache?.load?.(computerCacheScope(compId));
  return Array.isArray(cached?.tasks)?{...cached,hydratedFromCache:true}:null;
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
  const foregroundClean=!hydratedFromCache&&(typeof initialTasksLoaded!=='boolean'||initialTasksLoaded)
    &&!syncFailed&&(typeof refreshBusy==='undefined'||!refreshBusy)
    &&(typeof refreshAgain==='undefined'||!refreshAgain)&&!kickTimer;
  const savedAt=Date.now();
  saveComputerSnapshot(compId,{
    ...(prevSnap||{}),
    tasks:typeof archiveSnapshotTasks==='function'?archiveSnapshotTasks(snapshotTasks,scope):snapshotTasks.map(t=>({...t})),
    selected:selected||null,
    hostFilter:typeof hostFilter!=='undefined'?hostFilter:'all',
    statusFilter:typeof statusFilter!=='undefined'?statusFilter:'all',
    selectedGroupId:typeof selectedGroupId!=='undefined'?selectedGroupId:'',
    groupQuickFilter:typeof groupQuickFilter!=='undefined'?groupQuickFilter:'all',
    taskSearchQuery:typeof taskSearchQuery!=='undefined'?taskSearchQuery:'',
    listScrollTop:list?.scrollTop||0,
    antigravityStatus:antigravityStatus||null,
    installedHosts:typeof quotaInstalledHosts!=='undefined'&&quotaInstalledHosts?{...quotaInstalledHosts}:(prevSnap?.installedHosts||null),
    modelCatalog:Array.isArray(modelCatalog)?[...modelCatalog]:[],
    runningCount:metrics.running,
    unreadCount:metrics.unread,
    totalCount:metrics.total,
    hydratedFromCache,
    mirrorSyncedAt:foregroundClean?savedAt:(prevSnap?.mirrorSyncedAt||0),
    mirrorDirty:!foregroundClean,
    mirrorLive:backgroundEventsLive(compId),
    mirrorToken:latestMirrorTokens.get(compId)??prevSnap?.mirrorToken,
    savedAt,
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

function backgroundMirrorsHidden(){
  return globalThis.document?.visibilityState==='hidden';
}

function backgroundEventsLive(id){
  return Boolean(Tatai.computers?.isEventsLive?.(id));
}

function markBackgroundDirty(id){
  const snapshot=computerSnapshots.get(id);
  if(snapshot)snapshot.mirrorDirty=true;
  const entry=bgSyncEntries.get(id);
  if(entry)entry.dirty=true;
}

function pauseBackgroundSync(entry,{keepList=false,preserveFocus=false}={}){
  clearTimeout(entry.pollTimer);
  clearTimeout(entry.eventTimer);
  entry.pollTimer=entry.eventTimer=null;
  if(entry.busy||(!keepList&&(entry.focus||!backgroundEventsLive(entry.id))))markBackgroundDirty(entry.id);
  if(entry.busy)entry.again=true;
  entry.generation++;
  entry.abort?.abort();
  entry.focusTarget=null;
  if(!preserveFocus)entry.focus?.abort?.abort();
}

function stopBackgroundSync(compId,{preserveSessionId=null}={}){
  const entry=bgSyncEntries.get(compId);
  if(!entry)return;
  const focus=entry.focus;
  const task=computerSnapshots.get(compId)?.tasks?.find(task=>task.session_id===preserveSessionId);
  const preserveFocus=Boolean(focus?.sessionId===preserveSessionId&&task?.content_stamp===focus.stamp&&focus.promise);
  if(preserveFocus){
    focus.handoffEpoch=currentComputerEpoch();
    if(typeof inflightPrefetches!=='undefined'&&typeof prefetchSessionKey==='function'){
      const key=prefetchSessionKey(preserveSessionId);
      const adopted={key,epoch:focus.handoffEpoch,stamp:focus.stamp,controller:focus.abort,foreground:true,promise:focus.promise};
      inflightPrefetches.set(key,adopted);
      focus.promise.finally(()=>{if(inflightPrefetches.get(key)===adopted)inflightPrefetches.delete(key)}).catch(()=>{});
    }
  }
  pauseBackgroundSync(entry,{keepList:compId===currentActiveComputerId(),preserveFocus});
  bgSyncEntries.delete(compId);
}

function stopAllBackgroundSync(){
  for(const id of bgSyncEntries.keys())stopBackgroundSync(id);
}

function backgroundRequestCurrent(entry,transport,generation){
  return bgSyncEntries.get(entry.id)===entry&&entry.generation===generation&&!backgroundMirrorsHidden()
    &&currentActiveComputerId()!==entry.id&&Tatai.computers.transportFor(entry.id)===transport;
}

async function fetchBackgroundJson(transport,path,signal,current,ready=()=>true){
  const local=Tatai.computers.mode==='local';
  // Reserve HTTP/1.1 connections for the single event stream and foreground requests.
  while(local&&current()&&localBackgroundRequests.size>=LOCAL_BG_REQUEST_LIMIT){
    await Promise.race(localBackgroundRequests);
  }
  if(!current()||!ready())return null;
  const request=(async()=>{
    try{
      const response=await transport.request(path,{method:'GET',cache:'no-store',priority:'low',background:true,brokerWatch:false,signal});
      if(response?.status===400&&current())return {backgroundHttpStatus:400};
      if(response?.ok&&current())return await response.json();
      await response?.body?.cancel?.();
      return null;
    }catch(e){
      return null;
    }
  })();
  if(!local)return request;
  localBackgroundRequests.add(request);
  try{return await request;}
  finally{localBackgroundRequests.delete(request);}
}

function focusableBackgroundTasks(snapshot){
  return snapshot.tasks.filter(task=>task?.session_id&&!task.board_archived&&task.is_repo_integrator!==true);
}

function primaryBackgroundTask(snapshot,ordinary=focusableBackgroundTasks(snapshot)){
  return snapshot.tasks.find(task=>task?.session_id===snapshot.selected&&!task.board_archived&&!task.is_draft_creating)
    ||ordinary[0];
}

function backgroundFocusTasks(snapshot,previous,compId){
  const ordinary=focusableBackgroundTasks(snapshot);
  const primary=primaryBackgroundTask(snapshot,ordinary);
  const previousTasks=new Map((previous?.tasks||[]).map(task=>[task.session_id,task]));
  const activity=task=>Number(task.last_activity_at||task.updated_at||0);
  if(Tatai.computers?.mode==='relay'||(compId&&compId!=='local')){
    const running=task=>{
      if(task.is_draft_creating)return true;
      if(typeof isRemotePrefetchRunningTask==='function')return isRemotePrefetchRunningTask(task);
      if(task.needs_input||task.needs_approval||Number(task.pending_approvals)>0||task.awaiting)return false;
      if(task.team?.enabled)return task.team.status==='running';
      return ['running','starting','launching'].includes(task.status);
    };
    const settled=task=>{
      const old=previousTasks.get(task.session_id);
      return task.unread||task._unreadPrefetchHeld||task.needs_input||task.needs_approval
        ||Number(task.pending_approvals)>0||task.awaiting||task.team?.status==='paused_checkpoint'
        ||task.team?.final_gate_state?.status==='fuse_warning'||old&&running(old);
    };
    const ranked=ordinary.filter(task=>task!==primary&&!running(task)&&settled(task))
      .sort((a,b)=>activity(b)-activity(a));
    return [primary&&!running(primary)?primary:null,...ranked].filter(Boolean).slice(0,8);
  }
  const important=task=>{
    const old=previousTasks.get(task.session_id);
    return Boolean(['running','launching','starting'].includes(task.status)||task.is_draft_creating||task.team?.status==='running'
      ||task.needs_approval||task.pending_approvals>0||task.awaiting||task.needs_input||task.status_pending
      ||task.desktop_awaiting_question||task.team?.status==='paused_checkpoint'||task.team?.status==='failed'
      ||task.team?.final_gate_state?.status==='fuse_warning'
      ||task.unread||old&&(old.content_stamp!==task.content_stamp||old.status!==task.status));
  };
  const ranked=ordinary.filter(task=>task!==primary).sort((a,b)=>Number(important(b))-Number(important(a))||activity(b)-activity(a));
  return [primary,...ranked].filter(Boolean).slice(0,MAX_BG_FOCUS_TASKS);
}

function warmBackgroundFocus(entry,snapshot,previous){
  if(typeof messageCache==='undefined'||typeof conversationMessagesPath!=='function')return;
  entry.focusTarget={snapshot,tasks:backgroundFocusTasks(snapshot,previous,entry.id)};
  if(entry.focus?.sessionId){
    const latest=snapshot.tasks.find(task=>task.session_id===entry.focus.sessionId);
    if(!latest||latest.content_stamp!==entry.focus.stamp)entry.focus.abort?.abort();
  }
  drainBackgroundFocus(entry);
}

function drainBackgroundFocus(entry){
  if(entry.focus||!entry.focusTarget||backgroundMirrorsHidden()||currentActiveComputerId()===entry.id
    ||bgSyncEntries.get(entry.id)!==entry)return;
  const transport=Tatai.computers.transportFor(entry.id);
  if(!transport)return;
  const {generation}=entry;
  const job=entry.focus={abort:typeof AbortController==='function'?new AbortController():null,sessionId:null,stamp:null,promise:null};
  const current=()=>!job.abort?.signal.aborted&&(job.handoffEpoch
    ? !backgroundMirrorsHidden()&&currentActiveComputerId()===entry.id&&currentComputerEpoch()===job.handoffEpoch
    : backgroundRequestCurrent(entry,transport,generation));
  const foreground=()=>!job.handoffEpoch&&typeof foregroundMessagesBusy==='function'&&foregroundMessagesBusy();
  job.promise=(async()=>{
    try{
      while(current()&&entry.focusTarget&&!job.handoffEpoch){
        const {snapshot:target,tasks:focusTasks}=entry.focusTarget;
        entry.focusTarget=null;
        for(const [index,task] of focusTasks.entries()){
          if(!current()||job.handoffEpoch)break;
          const id=task.session_id;
          job.sessionId=id;job.stamp=task.content_stamp;
          const upToDate=()=>{
            const latest=job.handoffEpoch&&tasksOwnerComputerId===entry.id
              ?tasks.find(row=>row.session_id===id)
              :(computerSnapshots.get(entry.id)||target).tasks.find(row=>row.session_id===id);
            return current()&&latest?.content_stamp===job.stamp;
          };
          const cached=messageCache.peekFor(entry.id,id)||await messageCache.loadFor(entry.id,id);
          if(!upToDate())continue;
          if(task.content_stamp&&cached?.stamp===task.content_stamp)continue;
          const old=cached?.messages||[];
          const windowOpts={windowStart:cached?.windowStart??0,scope:computerCacheScope(entry.id)};
          let data;
          while(upToDate()){
            const pending=foreground();
            if(pending?.then){await waitForMessageSource(pending,job.abort?.signal);continue}
            if(pending)break;
            let yielded=false;
            const fetchMessages=path=>fetchBackgroundJson(transport,path,job.abort?.signal,upToDate,()=>{
              yielded=Boolean(foreground());return !yielded;
            });
            data=typeof fetchConversationMessages==='function'
              ?await fetchConversationMessages(id,old.length,cached?.revision,cached?.stamp,windowOpts,fetchMessages)
              :await fetchMessages(conversationMessagesPath(id,old.length,cached?.revision,cached?.stamp,windowOpts));
            if(!yielded)break;
          }
          if(!data||(!Array.isArray(data.messages)&&!data.unchanged)||!upToDate())continue;
          let merged=mergeMessages(old,data,cached?.windowStart??0);
          if(merged===null&&old.length){
            const fetchMessages=path=>fetchBackgroundJson(transport,path,job.abort?.signal,upToDate);
            data=typeof fetchConversationMessages==='function'
              ?await fetchConversationMessages(id,0,undefined,undefined,windowOpts,fetchMessages)
              :await fetchMessages(conversationMessagesPath(id,0,undefined,undefined,windowOpts));
            if(!data||!upToDate())continue;
            merged=mergeMessages([],data);
          }
          if(merged!==null){
            const windowStart=typeof messageResponseWindowStart==='function'
              ?messageResponseWindowStart(data,cached?.windowStart??0,old.length)
              :data.window_start??data.start??(old.length?(cached?.windowStart??0):0);
            messageCache.saveFor(entry.id,id,merged,data.revision,data.stamp??task.content_stamp,{source:index===0?'active':'prefetch',windowStart,total:data.total});
            if(job.handoffEpoch)return {...data,unchanged:false,window_reset:true,start:windowStart,window_start:windowStart,has_more:data.has_more??windowStart>0,messages:merged};
          }
        }
      }
      return null;
    }catch{return null}
    finally{
      if(entry.focus===job)entry.focus=null;
      drainBackgroundFocus(entry);
    }
  })();
}

async function syncBackgroundComputer(compId){
  const entry=bgSyncEntries.get(compId);
  if(!entry||backgroundMirrorsHidden()||currentActiveComputerId()===compId)return;
  if(entry.busy){entry.again=true;return;}
  const computers=Tatai.computers;
  const transport=computers.transportFor(compId);
  if(!transport){scheduleBgPoll(compId);return;}

  const {generation,token}=entry;
  const current=()=>backgroundRequestCurrent(entry,transport,generation);
  entry.busy=true;
  entry.again=false;
  const controller=entry.abort=typeof AbortController==='function'?new AbortController():null;
  try{
    const shared=typeof sessionsSyncState==='function'&&typeof buildSessionsRequestPath==='function'
      &&typeof applySessionsResponsePayload==='function'&&typeof computerCacheScope==='function';
    const syncState=shared?sessionsSyncState(computerCacheScope(compId)):null;
    let data=await fetchBackgroundJson(transport,shared?buildSessionsRequestPath(syncState,{wantArchived:false}):'/api/sessions',controller?.signal,current);
    if(data?.backgroundHttpStatus===400&&shared){
      syncState.legacyFullOnly=true;
      data=await fetchBackgroundJson(transport,'/api/sessions',controller?.signal,current);
    }
    if(!current())return;
    let sessions=shared?applySessionsResponsePayload(syncState,data):data?.sessions;
    if(sessions===null&&shared){
      syncState.rev='';
      data=await fetchBackgroundJson(transport,buildSessionsRequestPath(syncState,{wantArchived:false}),controller?.signal,current);
      if(!current())return;
      sessions=applySessionsResponsePayload(syncState,data);
    }
    if(!Array.isArray(sessions)||!current())return;
    if(typeof syncRunningRecentFinishedFor==='function')syncRunningRecentFinishedFor(compId,sessions);
    const previous=computerSnapshots.get(compId)||persistedComputerSnapshot(compId);
    const metrics=summarizeTaskMetrics(sessions);
    entry.dirty=entry.again||entry.eventTimer!==null;
    const snapshot={
      ...previous,
      tasks:sessions,
      installedHosts:data.installed_hosts||previous?.installedHosts||null,
      antigravityStatus:data.antigravity||previous?.antigravityStatus||null,
      hydratedFromCache:false,
      mirrorSyncedAt:Date.now(),
      mirrorDirty:entry.dirty,
      mirrorToken:token,
      mirrorLive:backgroundEventsLive(compId),
      totalCount:metrics.total,
      runningCount:metrics.running,
      unreadCount:metrics.unread,
    };
    saveComputerSnapshot(compId,snapshot);
    if(typeof boardSnapshotCache!=='undefined'&&typeof computerCacheScope==='function'){
      boardSnapshotCache?.save?.(computerCacheScope(compId),snapshot);
    }
    computers.reportMetrics?.(compId,metrics);
    syncTabBadgeTotal();
    if(current())warmBackgroundFocus(entry,snapshot,previous);
  }catch(e){
    // Keep the known list until the next change or fallback poll.
  }finally{
    entry.busy=false;
    entry.abort=null;
    if(bgSyncEntries.get(compId)===entry&&!backgroundMirrorsHidden()){
      if(entry.again&&entry.eventTimer===null)scheduleBackgroundChange(entry);
      scheduleBgPoll(compId);
    }
  }
}

function scheduleBgPoll(compId){
  const entry=bgSyncEntries.get(compId);
  if(!entry)return;
  if(backgroundEventsLive(compId)||backgroundMirrorsHidden()){
    clearTimeout(entry.pollTimer);
    entry.pollTimer=null;
  }else if(entry.pollTimer===null){
    entry.pollTimer=setTimeout(()=>{
      entry.pollTimer=null;
      if(!backgroundEventsLive(compId))void syncBackgroundComputer(compId);
    },BG_POLL_INTERVAL_MS);
  }
}

function scheduleBackgroundChange(entry,{immediate=false}={}){
  if(backgroundMirrorsHidden())return;
  if(entry.busy){entry.again=true;return;}
  if(immediate){
    clearTimeout(entry.eventTimer);
    entry.eventTimer=null;
    void syncBackgroundComputer(entry.id);
    return;
  }
  if(entry.eventTimer!==null)return;
  entry.eventTimer=setTimeout(()=>{
    entry.eventTimer=null;
    void syncBackgroundComputer(entry.id);
  },Tatai.computers.mode==='local'?20:350);
}

function reconcileBackgroundSync(computers,currentActiveId){
  if(typeof Tatai==='undefined'||typeof Tatai.computers?.transportFor!=='function'
    ||Tatai.shareGuest?.active||(typeof isShareGuest==='function'&&isShareGuest()))return;
  const activeIdNow=currentActiveId||currentActiveComputerId();
  reconciledActiveComputerId=activeIdNow;
  const items=Array.isArray(computers)?computers:(Tatai.computers.list?.()||[]);
  const desired=new Set();
  for(const item of items){
    if(!item?.id||item.id===activeIdNow||item.state!=='connected')continue;
    if(desired.size>=MAX_BG_SYNC_COMPUTERS)break;
    desired.add(item.id);
  }
  for(const id of bgSyncEntries.keys()){
    if(desired.has(id))continue;
    if(id!==activeIdNow)markBackgroundDirty(id);
    stopBackgroundSync(id);
  }
  for(const id of desired){
    if(bgSyncEntries.has(id))continue;
    const snapshot=computerSnapshots.get(id);
    const dirty=!snapshot?.mirrorSyncedAt||snapshot.mirrorDirty||!backgroundEventsLive(id);
    const knownRev=items.find(item=>item?.id===id)?.mirrorRev;
    const token=snapshot?.mirrorToken??latestMirrorTokens.get(id)??(knownRev==null?undefined:String(knownRev));
    const entry={id,dirty,busy:false,again:false,token,generation:0,
      abort:null,pollTimer:null,eventTimer:null,focus:null,focusTarget:null};
    bgSyncEntries.set(id,entry);
    if(dirty)scheduleBackgroundChange(entry,{immediate:true});
    scheduleBgPoll(id);
  }
}

function onBackgroundComputerEvent(evt){
  const {id,source,token}=evt;
  const entry=bgSyncEntries.get(id);
  if(source==='status'){
    if(!backgroundEventsLive(id))markBackgroundDirty(id);
    if(!entry)return;
    scheduleBgPoll(id);
    if(entry.dirty&&backgroundEventsLive(id))scheduleBackgroundChange(entry);
    return;
  }
  if(source!=='sse'&&source!=='peer-sse'&&source!=='resume')return;
  if(evt.state==='removed')latestMirrorTokens.delete(id);
  if(evt.connected===false){markBackgroundDirty(id);return;}
  const previous=entry?.token??latestMirrorTokens.get(id)??computerSnapshots.get(id)?.mirrorToken;
  if(token!==undefined)latestMirrorTokens.set(id,token);
  if(source!=='resume'&&token!==undefined&&token===previous)return;
  if(entry&&token!==undefined)entry.token=token;
  // The active list is refreshed by live-updates. Keep its saved mirror dirty
  // until the next background fetch so a rapid return cannot skip validation.
  if(id===currentActiveComputerId()&&!computerSnapshots.has(id))return;
  markBackgroundDirty(id);
  if(entry)scheduleBackgroundChange(entry);
}

function resumeBackgroundMirrors(){
  reconcileBackgroundSync();
  for(const entry of bgSyncEntries.values()){
    if(entry.dirty&&!entry.busy)scheduleBackgroundChange(entry,{immediate:true});
    scheduleBgPoll(entry.id);
  }
}

function handleComputerSwitched(detail){
  if(!detail)return;
  if(typeof closeTeamMentionPopover==='function')closeTeamMentionPopover();
  const prevId=detail.prevId,nextId=detail.id;
  if(typeof Tatai!=='undefined')Tatai.quickLinks?.update();
  const urlTarget=typeof consumePendingUrlTarget==='function'?consumePendingUrlTarget(nextId):null;
  const targetSessionId=urlTarget?.sessionId||null;
  if(!urlTarget&&typeof cancelPendingUrlPeer==='function')cancelPendingUrlPeer();
  if(prevId&&prevId!==nextId){
    if(selected&&(!tasksOwnerComputerId||tasksOwnerComputerId===prevId))promptDrafts.save(selected,$('prompt')?.value||'');
    if(!tasksOwnerComputerId||tasksOwnerComputerId===prevId)saveComputerNodeCaches(prevId);
    captureComputerSnapshot(prevId);
  }
  if(typeof activateRunningTracker==='function')activateRunningTracker(nextId);
  computerSwitchGen++;
  const epoch=currentComputerEpoch();

  // Foreground requests now own this computer's list and conversation.
  const nextSnapshot=computerSnapshots.get(nextId);
  const wantedFocus=targetSessionId||primaryBackgroundTask(nextSnapshot||{tasks:[]})?.session_id;
  stopBackgroundSync(nextId,{preserveSessionId:wantedFocus});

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
  if(typeof clearSelectedViewIntent==='function')clearSelectedViewIntent();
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

  const snap=computerSnapshots.get(nextId)||(nextId?persistedComputerSnapshot(nextId):null);
  const liveMirror=Boolean(snap&&!snap.hydratedFromCache&&snap.mirrorSyncedAt>0&&!snap.mirrorDirty
    &&backgroundEventsLive(nextId));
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
    if(typeof initialTasksLoaded==='boolean'&&liveMirror)initialTasksLoaded=true;
    if(typeof tasksHydratedFromCache==='boolean')tasksHydratedFromCache=!!snap?.hydratedFromCache;
    tasksOwnerComputerId=nextId;
    antigravityStatus=snap?.antigravityStatus||null;
    if(typeof resetQuotaVisibilityState==='function')resetQuotaVisibilityState(snap?.installedHosts||null);
    modelCatalog=Array.isArray(snap?.modelCatalog)?[...snap.modelCatalog]:[];
    globalThis.modelCatalog=modelCatalog;
    hostFilter=snap?.hostFilter||'all';
    statusFilter=normalizeStatusFilter(snap?.statusFilter);
    showArchived=statusFilter==='archived';
    if(typeof restoreNodeListMode==='function'){
      restoreNodeListMode(nextId,tasks,{
        selectedGroupId:snap?.selectedGroupId||'',
        groupQuickFilter:snap?.groupQuickFilter||'all',
      })
    }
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
    if(runEl)runEl.textContent=String(ordinary.filter(x=>!x.board_archived&&(
      typeof isRunningListTask==='function'?isRunningListTask(x)
        :x.status==='running'||x.status==='launching'||x.is_draft_creating
    )).length);
    selected=null;
    if(typeof clearSelectedViewIntent==='function')clearSelectedViewIntent();
    listSignature='';
    renderList();
    if(list&&snap?.listScrollTop)list.scrollTop=snap.listScrollTop;
    const realTasks=tasks.filter(task=>!task.is_draft_creating);
    const ordinaryTasks=realTasks.filter(task=>task.is_repo_integrator!==true);
    const restoredSelection=realTasks.find(task=>task.session_id===snap?.selected);
    const wanted=liveMirror?primaryBackgroundTask({tasks:realTasks,selected:snap.selected})?.session_id
      :restoredSelection?.session_id||ordinaryTasks.find(task=>!task.board_archived)?.session_id
        ||ordinaryTasks[0]?.session_id||realTasks[0]?.session_id;
    if(targetSessionId){
      select(targetSessionId,true,{skipNetworkIfFresh:liveMirror,explicitView:true});
    }else if(wanted&&matchMedia('(min-width:761px)').matches){
      select(wanted,false,{skipNetworkIfFresh:true,explicitView:false});
    }else{
      select(null,false);
    }
  }else{
    listSignature='';
    if(typeof clearSidebarFilterSlots==='function')clearSidebarFilterSlots();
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
    if(typeof restoreNodeListMode==='function'){
      restoreNodeListMode(nextId,[],{selectedGroupId:'',groupQuickFilter:'all'})
    }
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
    if(typeof clearSelectedViewIntent==='function')clearSelectedViewIntent();
    const targetName=detail.next?.name||'远程电脑';
    if(targetSessionId){
      select(targetSessionId,true,{explicitView:true});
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
  if(typeof syncUrlForActiveComputer==='function'&&typeof location!=='undefined'&&typeof history!=='undefined'){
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
  if(!liveMirror&&!backgroundMirrorsHidden()){
    Promise.resolve(refresh()).finally(()=>{
      if(!isCurrentComputerEpoch(epoch))return;
      clearTimeout(computerSwitchTimer);
      $('shell')?.classList?.remove?.('is-computer-switching');
    }).catch(()=>{});
  }
  if(typeof resetTeamCatalogForActiveComputer==='function')resetTeamCatalogForActiveComputer();
  for(const load of [
    ()=>{if(!modelCatalog.length) return loadModels();},
    ()=>typeof loadTeamCatalog==='function'?loadTeamCatalog(true):null,
    ()=>loadUsageLimits(),
    ()=>typeof loadAidenUsage==='function'?loadAidenUsage():null,
    ()=>loadClaudeUsage(),
    ()=>loadAntigravityUsage(),
    ()=>Tatai.approvals?.loadPermissions?.({force:true}),
    ()=>Tatai.health?.refreshSummary?.(),
  ]){
    void Promise.resolve().then(()=>{if(isCurrentComputerEpoch(epoch))return load();}).catch(()=>{});
  }
  reconcileBackgroundSync(Tatai.computers?.list?.(),nextId);
}

if(typeof Tatai!=='undefined'&&Tatai.computers){
  if(!Tatai.shareGuest?.active&&!(typeof isShareGuest==='function'&&isShareGuest())){
    Tatai.computers.subscribeEvents?.(onBackgroundComputerEvent,{mirrorsSessions:true});
  }
  if(typeof Tatai.computers.subscribeSwitch==='function'){
    Tatai.computers.subscribeSwitch(handleComputerSwitched);
  }
  if(typeof Tatai.computers.subscribe==='function'){
    Tatai.computers.subscribe((computers,activeIdNow)=>{
      // Managers publish the new active id before the switch captures the outgoing view.
      if(activeIdNow&&activeIdNow!==reconciledActiveComputerId){
        void Promise.resolve().then(()=>reconcileBackgroundSync());
      }else reconcileBackgroundSync(computers,activeIdNow);
      syncTabBadgeTotal();
    });
    reconcileBackgroundSync(Tatai.computers.list?.(),Tatai.computers.activeId?.());
    syncTabBadgeTotal();
  }
}

if(typeof document!=='undefined'&&typeof document.addEventListener==='function'){
  document.addEventListener('visibilitychange',()=>{
    if(document.visibilityState==='visible'){
      resumeBackgroundMirrors();
      if(typeof loadTeamCatalog==='function'&&!(typeof isShareGuest==='function'&&isShareGuest()))loadTeamCatalog(true);
    }else if(document.visibilityState==='hidden'){
      for(const entry of bgSyncEntries.values())pauseBackgroundSync(entry);
    }
  });
}

if(typeof addEventListener==='function'){
  addEventListener('pagehide',stopAllBackgroundSync);
  addEventListener('pageshow',event=>{
    if(event?.persisted)resumeBackgroundMirrors();
  });
}
