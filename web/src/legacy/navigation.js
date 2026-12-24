// Task selection and the two-level mobile navigation stack.

function pathSelection(){
  const path=location.pathname.slice(boardBase.length).match(/^\/tasks\/([^/]+)$/);
  const id=path?.[1]||new URLSearchParams(location.search).get('task');
  return idPattern.test(id||'')?id:null
}

function peerSelection(search=location.search){
  const raw=new URLSearchParams(search||'').get('peer');
  const val=typeof raw==='string'?raw.trim():'';
  return val||null
}

function isRemotePeerQuery(val){
  const clean=typeof val==='string'?val.trim():'';
  return Boolean(clean&&clean.toLowerCase()!=='local')
}

function hasRemoteUrlPeer(){
  return isRemotePeerQuery(peerSelection())
}

function matchPeerComputer(computers,rawPeer){
  const query=typeof rawPeer==='string'?rawPeer.trim():'';
  if(!query||query.toLowerCase()==='local')return null;
  const candidates=(Array.isArray(computers)?computers:[]).filter(c=>c&&c.id&&c.id!=='local'&&c.kind!=='local');
  const exact=candidates.find(c=>String(c.id)===query);
  if(exact)return exact;
  const lower=query.toLowerCase();
  for(const field of ['alias','slug','name']){
    const matched=candidates.find(c=>{
      const v=typeof c[field]==='string'?c[field].trim():'';
      return v&&v.toLowerCase()===lower
    });
    if(matched)return matched
  }
  return null
}

function peerParamForComputer(comp){
  if(!comp||comp==='local')return null;
  if(typeof comp==='string')return comp.toLowerCase()==='local'?null:comp;
  if(!comp.id||comp.id==='local'||comp.kind==='local')return null;
  return String(comp.id)
}

function activePeerParam(){
  if(typeof Tatai==='undefined'||!Tatai.computers)return null;
  if(Tatai.computers.mode==='relay')return null;
  const id=typeof Tatai.computers.activeId==='function'?Tatai.computers.activeId():'';
  if(!id||id==='local')return null;
  const comp=typeof Tatai.computers.active==='function'?Tatai.computers.active():null;
  if(comp&&(comp.id==='local'||comp.kind==='local'))return null;
  return String(comp?.id||id)
}

function boardListUrl(peer=activePeerParam()){
  const p=peerParamForComputer(peer);
  return p?boardPath('/?peer='+encodeURIComponent(p)):boardPath('/')
}

function boardTaskUrl(id,peer=activePeerParam()){
  const p=peerParamForComputer(peer);
  return p
    ?boardPath('/?task='+encodeURIComponent(id)+'&peer='+encodeURIComponent(p))
    :boardPath('/?task='+encodeURIComponent(id))
}

function syncUrlForActiveComputer({taskId=selected,preserveTaskPath=false,peerOverride=undefined}={}){
  if(typeof isShareGuest==='function'&&isShareGuest())return;
  if(typeof Tatai!=='undefined'&&Tatai.computers?.mode==='relay')return;
  const peer=peerOverride!==undefined?peerParamForComputer(peerOverride):activePeerParam();
  let nextUrl;
  const relPath=location.pathname.startsWith(boardBase)?location.pathname.slice(boardBase.length):location.pathname;
  if(preserveTaskPath&&taskId&&relPath==='/tasks/'+encodeURIComponent(taskId)){
    const params=new URLSearchParams(location.search||'');
    if(peer)params.set('peer',peer);
    else params.delete('peer');
    const qs=params.toString();
    nextUrl=location.pathname+(qs?'?'+qs:'');
  }else{
    nextUrl=taskId?boardTaskUrl(taskId,peer):boardListUrl(peer);
  }
  const curUrl=location.pathname+location.search;
  const baseState=history.state&&typeof history.state==='object'?history.state:{};
  const nextState=taskId?{...baseState,sbNav:'detail',taskId}:{...baseState,sbNav:'list'};
  if(!taskId)delete nextState.taskId;
  if(curUrl!==nextUrl){
    history.replaceState(nextState,'',nextUrl);
  }
}

let peerNavSeq=0;
let pendingUrlTarget=null;

function cancelPendingUrlPeer(){
  peerNavSeq++;
  pendingUrlTarget=null
}

function consumePendingUrlTarget(peerId){
  if(!pendingUrlTarget||pendingUrlTarget.peerId!==peerId)return null;
  const hit=pendingUrlTarget;
  pendingUrlTarget=null;
  return hit
}

async function waitForComputerList(computers){
  if(!computers)return [];
  try{
    if(typeof computers.whenReady==='function')await computers.whenReady();
    else if(typeof computers.refreshPeers==='function'){
      const existing=typeof computers.list==='function'?computers.list():[];
      if(!existing.some(c=>c&&c.id!=='local'&&c.kind!=='local'))await computers.refreshPeers();
    }
  }catch(e){}
  return typeof computers.list==='function'?computers.list():[]
}

async function invokeSelectComputer(id){
  const comp=typeof Tatai!=='undefined'?Tatai.computers:null;
  const sw=typeof Tatai!=='undefined'?Tatai.switcher:null;
  if(typeof comp?.selectComputer==='function')return await comp.selectComputer(id);
  if(typeof sw?.selectComputer==='function')return await sw.selectComputer(id);
  if(typeof comp?.switchTo==='function')return await comp.switchTo(id);
  return null
}

function isOfflinePeerState(comp){
  if(!comp)return false;
  return ['offline','waiting','revoked','keyLost','disconnected'].includes(comp.state)
}

function notifyPeerNotice(kind,target){
  const show=typeof Tatai!=='undefined'&&typeof Tatai.toast?.show==='function'?Tatai.toast.show:null;
  if(!show)return;
  if(kind==='unknown'){
    show('未找到设备「'+String(target||'')+'」，已保持在当前电脑','info');
    return
  }
  const label=String(target?.name||target?.alias||target?.slug||target?.id||'远程电脑');
  if(kind==='unpaired'){
    show('设备「'+label+'」尚未解锁，请先输入访问密码','info');
  }else if(kind==='revoked'){
    show('设备「'+label+'」的授权已失效，请重新验证密码','info');
  }else if(kind==='offline'){
    show('设备「'+label+'」当前离线，正在等待重连','info');
  }
}

async function applyUrlPeer({rawPeer,sessionId=null,fromPopState=false}={}){
  const seq=++peerNavSeq;
  const computers=typeof Tatai!=='undefined'?Tatai.computers:null;
  const wantedRemote=isRemotePeerQuery(rawPeer);
  if(!computers){
    if(wantedRemote)notifyPeerNotice('unknown',rawPeer);
    return {status:wantedRemote?'unknown':'local',switched:false}
  }
  const list=await waitForComputerList(computers);
  if(seq!==peerNavSeq)return {status:'stale',switched:false};

  if(!wantedRemote){
    const curId=typeof computers.activeId==='function'?computers.activeId():'local';
    if(computers.mode!=='relay'&&curId&&curId!=='local'){
      pendingUrlTarget={peerId:'local',sessionId,rawPeer:''};
      try{
        await invokeSelectComputer('local');
      }catch(e){
        pendingUrlTarget=null;
        return {status:'error',switched:false}
      }
      if(seq!==peerNavSeq)return {status:'stale',switched:false};
      const unconsumed=consumePendingUrlTarget('local');
      if(unconsumed){
        if(sessionId&&selected!==sessionId)select(sessionId,true,{explicitView:true});
        else if(!sessionId&&fromPopState&&(selected||draft))select(null,false);
        syncUrlForActiveComputer({taskId:sessionId||selected,preserveTaskPath:!!sessionId,peerOverride:null});
      }
      return {status:'local',switched:true}
    }
    if(fromPopState){
      if(sessionId!==selected||!!draft)select(sessionId,!!sessionId,{explicitView:!!sessionId});
      else if(sessionId&&typeof setSelectedViewIntent==='function'){
        setSelectedViewIntent(sessionId,{explicit:true});
        if(typeof syncSelectedViewedState==='function')syncSelectedViewedState()
      }
      if(typeof refresh==='function')refresh();
    }
    return {status:'local',switched:false}
  }

  const matched=matchPeerComputer(list,rawPeer);
  if(!matched){
    notifyPeerNotice('unknown',rawPeer);
    return {status:'unknown',switched:false,rawPeer}
  }

  if(matched.state==='unpaired'||matched.needsUnlock){
    try{
      await invokeSelectComputer(matched.id);
    }catch(e){}
    if(typeof Tatai==='undefined'||!Tatai.switcher)notifyPeerNotice('unpaired',matched);
    return {status:'unpaired',switched:false,peer:matched}
  }

  if(isOfflinePeerState(matched)){
    notifyPeerNotice(matched.state==='revoked'||matched.state==='keyLost'?'revoked':'offline',matched);
  }

  const prevActiveId=typeof computers.activeId==='function'?computers.activeId():'';
  const alreadyActive=prevActiveId===matched.id;
  pendingUrlTarget={peerId:matched.id,sessionId,rawPeer};
  try{
    await invokeSelectComputer(matched.id);
  }catch(e){
    pendingUrlTarget=null;
    notifyPeerNotice('offline',matched);
    return {status:'error',switched:false,peer:matched}
  }
  if(seq!==peerNavSeq)return {status:'stale',switched:false};
  const unconsumed=consumePendingUrlTarget(matched.id);
  if(alreadyActive||unconsumed){
    if(sessionId){
      if(selected!==sessionId||!!draft)select(sessionId,true,{explicitView:true});
      else if(typeof setSelectedViewIntent==='function'){
        setSelectedViewIntent(sessionId,{explicit:true});
        if(typeof syncSelectedViewedState==='function')syncSelectedViewedState()
      }
    }else if(fromPopState&&(selected||draft)){
      select(null,false);
    }
    syncUrlForActiveComputer({taskId:sessionId||selected,preserveTaskPath:!!sessionId,peerOverride:matched});
    if(alreadyActive&&typeof refresh==='function')refresh();
  }
  return {status:isOfflinePeerState(matched)?'offline':'matched',switched:!alreadyActive,peer:matched}
}

function defaultLocalInitialSelection(){
  const mobile=typeof isMobileLayout==='function'&&isMobileLayout();
  if(mobile||!Array.isArray(tasks)||!tasks.length)return null;
  const pref=typeof hydratedSelectedId==='string'?hydratedSelectedId:null;
  return pref&&tasks.some(x=>x&&x.session_id===pref)?pref:(
    tasks.find(x=>x&&!x.board_archived&&x.is_repo_integrator!==true)?.session_id||
    tasks.find(x=>x&&!x.board_archived)?.session_id||tasks[0]?.session_id||null
  )
}

function select(id,_markAsRead=false,opts=null){
  const task=id&&Array.isArray(tasks)?tasks.find(x=>x.session_id===id)||null:null;
  if(typeof cancelOtherMessagePrefetches==='function')cancelOtherMessagePrefetches(id,{keepStamp:task?.content_stamp});
  if(id&&typeof removeCompletedPrefetch==='function')removeCompletedPrefetch(id);
  if(typeof closeTeamMentionPopover==='function')closeTeamMentionPopover();
  if(typeof abortSessionTeamDetailFetch==='function')abortSessionTeamDetailFetch();
  if(selected!==id&&typeof closeSessionTeamModal==='function')closeSessionTeamModal();
  const prevPhotoKey=selected,leavingDraft=!!draft;
  const wasListVisible=isListVisible();
  if(wasListVisible)saveListScroll();
  cancelAnimationFrame(listScrollFrame);
  listScrollFrame=0;
  if(draft)endDraft();
  if(selected!==id&&typeof closeFilePreview==='function')closeFilePreview(true);
  if(typeof closeDetailMore==='function')closeDetailMore();
  if((selected!==id||!id)&&typeof cancelTitleEdit==='function')cancelTitleEdit(false);
  if(selected!==id&&typeof resetChatSearchForSession==='function')resetChatSearchForSession(id);
  selectionGeneration++;
  messagesAbort?.abort();
  if(typeof abortArchiveBindingFetch==='function')abortArchiveBindingFetch();
  if(typeof abortFollowupFetch==='function')abortFollowupFetch();
  if(typeof abortConfirmationFetch==='function')abortConfirmationFetch();
  syncFailed=false;
  if(typeof clearSyncRetry==='function')clearSyncRetry();
  staleSince=0;
  shownStamp=null;
  fullReload=false;
  if(typeof cancelConversationLoading==='function')cancelConversationLoading();
  if(typeof pendingCacheLoad!=='undefined')pendingCacheLoad=null;
  if(typeof messagesLoading!=='undefined')messagesLoading=false;
  if(typeof sessionInitialSyncPending!=='undefined')sessionInitialSyncPending=false;
  if(typeof lastSelectedSyncSig!=='undefined')lastSelectedSyncSig='';
  if(typeof lastSelectedRunning!=='undefined')lastSelectedRunning=null;
  conversationScroller.reset();
  if(selected&&selected!==id&&typeof sessionNodeCaches!=='undefined'&&messageNodes.size){
    sessionNodeCaches.delete(selected);
    sessionNodeCaches.set(selected,{entries:new Map(messageNodes),labelProvider:messageNodes.labelProvider});
    const limit=typeof SESSION_NODE_CACHE_LIMIT==='number'?SESSION_NODE_CACHE_LIMIT:8;
    while(sessionNodeCaches.size>limit)sessionNodeCaches.delete(sessionNodeCaches.keys().next().value)
  }
  messageNodes.clear();
  delete messageNodes.labelProvider;
  if(id&&typeof sessionNodeCaches!=='undefined'&&sessionNodeCaches.has(id)){
    const saved=sessionNodeCaches.get(id);
    sessionNodeCaches.delete(id);
    sessionNodeCaches.set(id,saved);
    const imgCache=typeof Tatai!=='undefined'?Tatai.net?.transport?.images:null;
    const checkBlob=typeof imgCache?.hasUrl==='function';
    for(const [k,v] of saved.entries){
      if(checkBlob&&typeof v?.node?.querySelectorAll==='function'){
        let stale=false;
        for(const img of v.node.querySelectorAll('img[src^="blob:"]')){
          const u=img.getAttribute?.('src')||img.src||'';
          if(u&&!imgCache.hasUrl(u)){stale=true;break}
        }
        if(stale)continue
      }
      messageNodes.set(k,v)
    }
    if(saved.labelProvider)messageNodes.labelProvider=saved.labelProvider
  }
  if(selected!==id||leavingDraft){
    if(selected)promptDrafts.save(selected,$('prompt').value);
    $('prompt').value=id?promptDrafts.load(id):''
  }
  selected=id;
  if(typeof setSelectedViewIntent==='function')setSelectedViewIntent(id,{explicit:Boolean(id&&opts?.explicitView)});
  if(prevPhotoKey!==id||leavingDraft){
    if(typeof switchPendingPhotos==='function')switchPendingPhotos(prevPhotoKey,id);
    else clearPendingPhotos()
  }
  finalOnly=false;
  if(id)try{finalOnly=globalThis.localStorage?.getItem(finalOnlyKey+id)==='true'}catch(e){}
  $('final-only').checked=finalOnly;
  const foBtn=$('final-only-btn');
  if(foBtn){
    foBtn.setAttribute('aria-pressed',String(finalOnly));
    foBtn.classList?.toggle?.('active',finalOnly)
  }
  messages.classList?.toggle?.('final-only-mode',finalOnly);
  pendingRead=false;
  interruptNotice='';
  $('settings-panel').hidden=true;
  if($('settings-backdrop'))$('settings-backdrop').hidden=true;
  $('settings-toggle').setAttribute('aria-expanded','false');
  $('shell').classList.toggle('mobile-detail',!!id);
  schedulePromptResize();
  shownRevision=-1;
  renderedCount=0;
  lastWasProcess=false;
  serverMessages=[];
  if(typeof serverWindowStart!=='undefined')serverWindowStart=0;
  if(typeof serverTotalMessages!=='undefined')serverTotalMessages=0;
  if(typeof hasOlderMessages!=='undefined')hasOlderMessages=false;
  if(typeof loadingOlderMessages!=='undefined')loadingOlderMessages=false;
  if(typeof olderMessagesError!=='undefined')olderMessagesError='';
  if(typeof currentTurnMetrics!=='undefined')currentTurnMetrics=null;
  followup=null;
  if(typeof queuedMessages!=='undefined')queuedMessages=[];
  if(typeof queuedEditingId!=='undefined')queuedEditingId=null;
  if(typeof queuedBusyId!=='undefined')queuedBusyId=null;
  quote=null;
  questionGroups=[];
  questionSignature="";
  questionConnected=false;
  chosenModel='';
  chosenEffort='';
  settingsSignature='';
  const hasPreloadedQuestions=!!id&&typeof hydratePendingQuestionsFromTask==='function'&&hydratePendingQuestionsFromTask(id,task);
  if(!hasPreloadedQuestions){
    const notice=$('question-notice');
    if(notice)notice.textContent='';
    renderQuestions({preserveDismissal:true})
  }
  listSignature='';
  const revealList=!wasListVisible&&isListVisible();
  renderList(revealList);
  if(!id&&revealList){
    restoringListScroll=true;
    try{list.scrollTop=savedListScrollTop}finally{restoringListScroll=false}
    listScrollFrame=requestAnimationFrame(()=>{
      listScrollFrame=0;
      if(!selected&&!draft&&isListVisible()){
        restoringListScroll=true;
        try{list.scrollTop=savedListScrollTop}finally{restoringListScroll=false}
      }
    })
  }
  if(id){
    if(typeof messageCache!=='undefined')messageCache?.touch?.(id,{opened:true});
    if(typeof boardSnapshotCache!=='undefined'&&boardSnapshotCache&&typeof boardSnapshotCache.touchSelected==='function'){
      boardSnapshotCache.touchSelected(typeof activeComputerScope==='function'?activeComputerScope():'',id);
    }
    if(task&&Array.isArray(task.pending_outbox)&&task.pending_outbox.length&&typeof reconcileOutbox==='function')reconcileOutbox(id,task.pending_outbox);
    const gen=selectionGeneration;
    const head=$('detail-head'),composer=$('composer-area');
    if(head)head.hidden=false;
    if(composer)composer.hidden=false;
    conversationScroller.reset();
    showCachedConversation(id,gen);
    showTask();
    const fresh=typeof selectedMessagesAreFresh==='function'&&selectedMessagesAreFresh(task);
    const canUseCompletedCache=opts?.skipNetworkIfFresh&&task?.status==='completed'&&fresh;
    let messagesJob;
    if(canUseCompletedCache){
      finishCachedMessageSync();
      if(typeof syncSelectedViewedState==='function')syncSelectedViewedState();
    }else{
      const showUnseenSync=task?.unread&&shownRevision>=0;
      if(!showUnseenSync&&typeof showSync==='function')showSync();
      if(typeof sessionInitialSyncPending!=='undefined')sessionInitialSyncPending=true;
      if(showUnseenSync&&typeof showSync==='function')showSync();
      messagesJob=refreshMessages();
    }
    const deferAuxiliary=!fresh&&typeof messagesJob?.then==='function';
    const pending=[];
    const auxiliary=(run,urgent=false)=>{
      if(deferAuxiliary&&!urgent)pending.push(run);
      else run()
    };
    const guest=typeof isShareGuest==='function'&&isShareGuest();
    const running=['running','launching'].includes(task?.status)||task?.team?.status==='running'||task?.status_pending;
    if(!guest&&task?.team?.enabled&&typeof refreshSessionTeamDetail==='function'){
      auxiliary(()=>refreshSessionTeamDetail(id,{force:!!task.team.slim}),task.team.slim)
    }
    auxiliary(()=>refreshQuestions(),running||task?.needs_input||task?.pending_questions?.length);
    if(canUseCompletedCache||(task&&typeof taskNeedsLiveMessageSync==='function'&&taskNeedsLiveMessageSync(task))){
      refreshFollowup()
    }
    if(!guest){
      if(typeof refreshArchiveBinding==='function')auxiliary(()=>refreshArchiveBinding({force:true}));
      auxiliary(()=>refreshConfirmation(),running||task?.awaiting);
      if(typeof Tatai!=='undefined'&&typeof Tatai.approvals?.selectSession==='function'){
        const urgent=task?.needs_approval||Number(task?.pending_approvals)>0;
        if(deferAuxiliary&&!urgent&&prevPhotoKey&&prevPhotoKey!==id)Tatai.approvals.selectSession(null,null);
        auxiliary(()=>Tatai.approvals.selectSession(id,task),urgent)
      }
    }
    if(pending.length){
      let timer;
      const deadline=new Promise(resolve=>{
        timer=setTimeout(resolve,400);
        timer?.unref?.()
      });
      Promise.race([Promise.resolve(messagesJob).catch(()=>{}),deadline]).then(()=>{
        clearTimeout(timer);
        if(selectionGeneration===gen&&selected===id)for(const run of pending)run()
      })
    }
  }else{
    if(typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.selectSession==='function')Tatai.approvals.selectSession(null,null);
    if(typeof showSync==='function')showSync();
    const loadingNow=typeof initialTasksLoaded==='boolean'&&!initialTasksLoaded&&(!Array.isArray(tasks)||!tasks.length);
    const placeholder=loadingNow&&typeof loadingConversationNode==='function'?loadingConversationNode('正在连接并加载会话…'):empty('请选择左侧任务');
    messages.replaceChildren(placeholder);showTask()
  }
  if(typeof renderSessionRefBar==='function')renderSessionRefBar()
}

// Two-level mobile navigation stack: [List] <-> [List, Detail|Draft].
let backPending=false,backFallbackTimer=0;

function initNavigation(){
  let initialId=pathSelection();
  const explicitView=!!initialId;
  const rawPeer=peerSelection();
  const remotePeerRequested=isRemotePeerQuery(rawPeer);
  const preservedFromList=history.state?.sbNav==='detail'&&history.state?.fromList===true&&history.length>1;
  const mobile=typeof isMobileLayout==='function'&&isMobileLayout();
  if(!remotePeerRequested&&!initialId){
    initialId=defaultLocalInitialSelection();
  }
  const detailUrl=location.pathname+location.search;
  if(initialId&&mobile&&!preservedFromList){
    history.replaceState({sbNav:'list',syntheticBase:true},'',boardListUrl(remotePeerRequested?rawPeer:null));
    history.pushState({sbNav:'detail',fromList:true,taskId:initialId},'',detailUrl)
  }else{
    history.replaceState(initialId?{sbNav:'detail',fromList:preservedFromList,taskId:initialId}:{sbNav:'list'},'',detailUrl)
  }
  if(remotePeerRequested){
    const initialFilter=typeof statusFilter==='string'?statusFilter:null;
    return applyUrlPeer({rawPeer,sessionId:initialId,fromPopState:false}).then(result=>{
      // Restoring the peer can replace the initial filter with its cold snapshot.
      if(result?.switched&&initialFilter&&statusFilter!==initialFilter)setStatusFilter(initialFilter);
      return result
    })
  }
  select(initialId,!!initialId,{explicitView})
}

function navigateToTask(id){
  if(!id){navigateBackToList();return}
  if(typeof id==='string'&&id.startsWith('draft:')){navigateToPendingDraft(id.slice(6));return}
  backPending=false;
  clearTimeout(backFallbackTimer);
  const url=boardTaskUrl(id);
  if(selected===id&&!draft){
    if(typeof messageCache!=='undefined')messageCache?.touch?.(id,{opened:true});
    if(typeof cancelRowTitleEdit==='function')cancelRowTitleEdit(true);
    if(location.pathname+location.search!==url||history.state?.sbNav!=='detail')history.replaceState({sbNav:'detail',fromList:isMobileLayout()&&!!history.state?.fromList,taskId:id},'',url);
    if(isMobileLayout()){
      saveListScroll();
      const shell=$('shell');
      if(!shell.classList.contains('mobile-detail')){
        shell.classList.add('mobile-detail');
        conversationScroller?.keepBottomIfNear?.()
      }
    }
    if(typeof setSelectedViewIntent==='function')setSelectedViewIntent(id,{explicit:true});
    const task=tasks.find(x=>x.session_id===id);
    if(task&&typeof Tatai!=='undefined'&&Tatai.tabBadge&&typeof Tatai.tabBadge.setPageTitle==='function'){
      const clean=(typeof cleanTaskTitle==='function'?cleanTaskTitle(task):String(task.title||'').trim())||String(task.title||'').trim();
      const navTitle=(task.project_name?task.project_name+' · ':'')+clean;
      if(navTitle)Tatai.tabBadge.setPageTitle(navTitle);
    }
    if(task&&Array.isArray(task.pending_outbox)&&task.pending_outbox.length&&typeof reconcileOutbox==='function'){
      if(reconcileOutbox(id,task.pending_outbox)&&typeof renderConversation==='function')renderConversation()
    }
    if(task?.status==='completed'&&typeof selectedMessagesAreFresh==='function'&&selectedMessagesAreFresh(task)){
      finishCachedMessageSync();
      if(typeof syncSelectedViewedState==='function')syncSelectedViewedState();
    }else{
      if(task?.unread&&typeof sessionInitialSyncPending!=='undefined')sessionInitialSyncPending=true;
      if(task?.unread&&typeof showSync==='function')showSync();
      if(typeof refreshMessages==='function')refreshMessages();
    }
    if(typeof refreshFollowup==='function')refreshFollowup();
    if(typeof syncSelectedViewedState==='function')syncSelectedViewedState();
    return
  }
  if(typeof cancelRowTitleEdit==='function')cancelRowTitleEdit(false);
  const mobile=isMobileLayout(),inDetail=!!selected||!!draft||history.state?.sbNav==='detail';
  if(mobile&&!inDetail)history.pushState({sbNav:'detail',fromList:true,taskId:id},'',url);else history.replaceState({sbNav:'detail',fromList:mobile&&!!history.state?.fromList,taskId:id},'',url);
  select(id,false,{skipNetworkIfFresh:true,explicitView:true});
  if(typeof syncSelectedViewedState==='function')syncSelectedViewedState()
}

function navigateToPendingDraft(draftId){
  if(typeof pendingNewSessions==='undefined')return;
  const entry=pendingNewSessions.get(draftId);
  if(entry?.threadId){navigateToTask(entry.threadId,true);return}
  const sameEpoch=typeof samePendingNewSessionEpoch==='function'
    ?samePendingNewSessionEpoch(entry?.epoch)
    :entry?.epoch===pendingNewSessionEpoch();
  if(entry?.draftRef?.sending&&entry.scope===pendingNewSessionScope()&&sameEpoch){
    navigateToDraft(null,entry.draftRef)
  }
}

function navigateToSavedDraft(draftId){
  const saved=getOpenDrafts().find(item=>item.id===draftId);
  if(saved&&!pendingNewSessions.get(draftId)?.draftRef?.sending)navigateToDraft(null,saved)
}

function navigateToDraft(preset,pendingDraft=null){
  if(typeof isShareGuest==='function'&&isShareGuest())return;
  backPending=false;
  clearTimeout(backFallbackTimer);
  if(typeof cancelRowTitleEdit==='function')cancelRowTitleEdit(false);
  const url=boardListUrl(),mobile=isMobileLayout(),inDetail=!!selected||!!draft||history.state?.sbNav==='detail';
  if(mobile&&!inDetail)history.pushState({sbNav:'detail',fromList:true,draft:true},'',url);else history.replaceState({sbNav:'detail',fromList:mobile&&!!history.state?.fromList,draft:true},'',url);
  startDraft(preset,pendingDraft)
}

function navigateBackToList(){
  if(backPending)return;
  closeTransientOverlays();
  if(history.state?.sbNav==='detail'&&history.state?.fromList===true&&history.length>1){
    backPending=true;
    clearTimeout(backFallbackTimer);
    backFallbackTimer=setTimeout(()=>{
      if(!backPending)return;
      backPending=false;
      history.replaceState({sbNav:'list'},'',boardListUrl());
      select(null)
    },250);
    history.back()
  }else{
    history.replaceState({sbNav:'list'},'',boardListUrl());
    select(null)
  }
}

function handlePopState(){
  backPending=false;
  clearTimeout(backFallbackTimer);
  if(typeof filePreviewOpen!=='undefined'&&filePreviewOpen&&!$('lightbox').hidden&&history.state?.sbFilePreview&&!history.state?.sbLightbox){closeLightbox(true);return}
  closeTransientOverlays();
  const id=pathSelection();
  const rawPeer=peerSelection();
  if(!id&&history.state?.draft)history.replaceState({sbNav:'list'},'',boardListUrl(isRemotePeerQuery(rawPeer)?rawPeer:activePeerParam()));else if(history.state?.sbLightbox||history.state?.sbFilePreview){
    const cleanState={...history.state};
    delete cleanState.sbLightbox;
    delete cleanState.sbFilePreview;
    history.replaceState(cleanState,'',location.pathname+location.search)
  }
  const computers=typeof Tatai!=='undefined'?Tatai.computers:null;
  const needsPeerSync=Boolean(computers&&(isRemotePeerQuery(rawPeer)||(computers.mode!=='relay'&&computers.isActiveRemote?.())));
  if(needsPeerSync){
    return applyUrlPeer({rawPeer,sessionId:id,fromPopState:true})
  }
  if(id!==selected||!!draft)select(id,!!id,{explicitView:!!id});
  else if(id&&typeof setSelectedViewIntent==='function'){
    setSelectedViewIntent(id,{explicit:true});
    if(typeof syncSelectedViewedState==='function')syncSelectedViewedState()
  }
  refresh()
}
