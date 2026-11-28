// Bridge between Tatai.computers and legacy UI state: zero-reload hot-swap with per-computer snapshots.

const computerSnapshots=new Map();
let computerSwitchTimer=0;

function activeComputerScope(){
  const id=typeof Tatai!=='undefined'&&Tatai.computers&&typeof Tatai.computers.activeId==='function'?Tatai.computers.activeId():'';
  if(!id||id==='local')return '';
  return 'pc:'+id+':';
}

function captureComputerSnapshot(compId){
  if(!compId)return;
  const activeTasks=Array.isArray(tasks)?tasks.filter(t=>t&&!t.board_archived):[];
  computerSnapshots.set(compId,{
    tasks:Array.isArray(tasks)?tasks.map(t=>({...t})):[],
    selected:selected||null,
    hostFilter:typeof hostFilter!=='undefined'?hostFilter:'all',
    statusFilter:typeof statusFilter!=='undefined'?statusFilter:'all',
    taskSearchQuery:typeof taskSearchQuery!=='undefined'?taskSearchQuery:'',
    listScrollTop:list?.scrollTop||0,
    antigravityStatus:antigravityStatus||null,
    modelCatalog:Array.isArray(modelCatalog)?[...modelCatalog]:[],
    runningCount:activeTasks.filter(t=>t.status==='running').length,
    unreadCount:activeTasks.filter(t=>t.unread).length,
    totalCount:activeTasks.length,
    savedAt:Date.now(),
  });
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

function syncActiveComputerMetrics(){
  if(typeof Tatai==='undefined'||!Tatai.computers||typeof Tatai.computers.reportActiveMetrics!=='function')return;
  if(!Array.isArray(tasks))return;
  const active=tasks.filter(t=>t&&!t.board_archived);
  const running=active.filter(t=>t.status==='running').length;
  const unread=active.filter(t=>t.unread).length;
  const pending=active.filter(t=>typeof isTaskPending==='function'?isTaskPending(t):!!(t.needs_approval||t.awaiting==='question')).length;
  Tatai.computers.reportActiveMetrics({total:active.length,running,unread,pending});
}

function handleComputerSwitched(detail){
  if(!detail)return;
  const prevId=detail.prevId,nextId=detail.id;
  if(prevId&&prevId!==nextId){
    if(selected)promptDrafts.save(selected,$('prompt')?.value||'');
    captureComputerSnapshot(prevId);
  }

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

  // Clear DOM message node caches so previous computer's bubbles/blob URLs never bleed over.
  selectionGeneration++;
  messageNodes.clear();
  delete messageNodes.labelProvider;
  sessionNodeCaches.clear();
  confirmationBySession.clear();
  optimisticBySession.clear();
  readingIds.clear();
  if(typeof markedReadStamps!=='undefined'&&markedReadStamps?.clear)markedReadStamps.clear();

  // Subtle top progress bar & smooth swap fade.
  const shellEl=$('shell');
  if(shellEl){
    shellEl.classList?.add?.('is-computer-switching');
    clearTimeout(computerSwitchTimer);
    computerSwitchTimer=setTimeout(()=>{shellEl.classList?.remove?.('is-computer-switching')},1200);
  }

  const snap=computerSnapshots.get(nextId);
  if(snap){
    tasks=snap.tasks.map(t=>({...t}));
    antigravityStatus=snap.antigravityStatus||null;
    modelCatalog=Array.isArray(snap.modelCatalog)?[...snap.modelCatalog]:[];
    hostFilter=snap.hostFilter||'all';
    statusFilter=snap.statusFilter||'all';
    showArchived=statusFilter==='archived';
    taskSearchQuery=snap.taskSearchQuery||'';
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
    selected=null;
    listSignature='';
    renderList();
    if(list&&snap.listScrollTop)list.scrollTop=snap.listScrollTop;
    const wanted=snap.selected&&tasks.some(x=>x.session_id===snap.selected)?snap.selected:(tasks[0]?.session_id||null);
    if(wanted&&matchMedia('(min-width:761px)').matches){
      select(wanted,false);
    }else{
      select(null,false);
    }
  }else{
    tasks=[];
    antigravityStatus=null;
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
    renderComputerLoadingSkeleton();
    const targetName=detail.next?.name||'远程电脑';
    messages.replaceChildren(empty('正在连接「'+targetName+'」并读取会话…'));
  }

  // Update connection label & reconnect live stream + refresh all domains for the new computer.
  const connEl=$('connection');
  if(connEl){
    connEl.textContent='正在同步「'+(detail.next?.name||'电脑')+'」…';
    connEl.className='connection loading';
  }
  connectEvents();
  schedulePoll();
  Promise.resolve(refresh()).finally(()=>{
    clearTimeout(computerSwitchTimer);
    $('shell')?.classList?.remove?.('is-computer-switching');
  });
  loadModels();
  if(typeof loadTeamCatalog==='function')loadTeamCatalog();
  loadUsageLimits();
  loadClaudeUsage();
  loadAntigravityUsage();
  Tatai.approvals?.loadPermissions?.({force:true});
  Tatai.health?.refreshSummary?.();
}

if(typeof Tatai!=='undefined'&&Tatai.computers&&typeof Tatai.computers.subscribeSwitch==='function'){
  Tatai.computers.subscribeSwitch(handleComputerSwitched);
}
