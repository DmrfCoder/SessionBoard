// Task selection and the two-level mobile navigation stack.

function pathSelection(){
  const path=location.pathname.slice(boardBase.length).match(/^\/tasks\/([^/]+)$/);
  const id=path?.[1]||new URLSearchParams(location.search).get('task');
  return idPattern.test(id||'')?id:null
}

function select(id,markAsRead=false,opts=null){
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
  pendingRead=markAsRead;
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
  const preservedFromList=history.state?.sbNav==='detail'&&history.state?.fromList===true&&history.length>1;
  const mobile=typeof isMobileLayout==='function'&&isMobileLayout();
  if(!initialId&&!mobile&&Array.isArray(tasks)&&tasks.length){
    const pref=typeof hydratedSelectedId==='string'?hydratedSelectedId:null;
    initialId=pref&&tasks.some(x=>x&&x.session_id===pref)?pref:(
      tasks.find(x=>x&&!x.board_archived&&x.is_repo_integrator!==true)?.session_id||
      tasks.find(x=>x&&!x.board_archived)?.session_id||tasks[0]?.session_id||null
    );
  }
  const detailUrl=location.pathname+location.search;
  if(initialId&&mobile&&!preservedFromList){
    history.replaceState({sbNav:'list',syntheticBase:true},'',boardPath('/'));
    history.pushState({sbNav:'detail',fromList:true,taskId:initialId},'',detailUrl)
  }else{
    history.replaceState(initialId?{sbNav:'detail',fromList:preservedFromList,taskId:initialId}:{sbNav:'list'},'',detailUrl)
  }
  select(initialId,!!initialId)
}

function navigateToTask(id,markAsRead=true){
  if(!id){navigateBackToList();return}
  if(typeof id==='string'&&id.startsWith('draft:')){navigateToPendingDraft(id.slice(6));return}
  backPending=false;
  clearTimeout(backFallbackTimer);
  const url=boardPath('/?task='+encodeURIComponent(id));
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
    const task=tasks.find(x=>x.session_id===id);
    if(task&&typeof Tatai!=='undefined'&&Tatai.tabBadge&&typeof Tatai.tabBadge.setPageTitle==='function'){
      const clean=(typeof cleanTaskTitle==='function'?cleanTaskTitle(task):String(task.title||'').trim())||String(task.title||'').trim();
      const navTitle=(task.project_name?task.project_name+' · ':'')+clean;
      if(navTitle)Tatai.tabBadge.setPageTitle(navTitle);
    }
    if(task&&Array.isArray(task.pending_outbox)&&task.pending_outbox.length&&typeof reconcileOutbox==='function'){
      if(reconcileOutbox(id,task.pending_outbox)&&typeof renderConversation==='function')renderConversation()
    }
    if(markAsRead)pendingRead=true;
    if(task?.status==='completed'&&typeof selectedMessagesAreFresh==='function'&&selectedMessagesAreFresh(task)){
      finishCachedMessageSync();
    }else{
      if(task?.unread&&typeof sessionInitialSyncPending!=='undefined')sessionInitialSyncPending=true;
      if(task?.unread&&typeof showSync==='function')showSync();
      if(markAsRead&&task?.unread&&task.status==='completed')markRead(id);
      if(typeof refreshMessages==='function')refreshMessages();
    }
    if(typeof refreshFollowup==='function')refreshFollowup();
    return
  }
  if(typeof cancelRowTitleEdit==='function')cancelRowTitleEdit(false);
  const mobile=isMobileLayout(),inDetail=!!selected||!!draft||history.state?.sbNav==='detail';
  if(mobile&&!inDetail)history.pushState({sbNav:'detail',fromList:true,taskId:id},'',url);else history.replaceState({sbNav:'detail',fromList:mobile&&!!history.state?.fromList,taskId:id},'',url);
  select(id,markAsRead,{skipNetworkIfFresh:true})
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
  const url=boardPath('/'),mobile=isMobileLayout(),inDetail=!!selected||!!draft||history.state?.sbNav==='detail';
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
      history.replaceState({sbNav:'list'},'',boardPath('/'));
      select(null)
    },250);
    history.back()
  }else{
    history.replaceState({sbNav:'list'},'',boardPath('/'));
    select(null)
  }
}

function handlePopState(){
  backPending=false;
  clearTimeout(backFallbackTimer);
  if(typeof filePreviewOpen!=='undefined'&&filePreviewOpen&&!$('lightbox').hidden&&history.state?.sbFilePreview&&!history.state?.sbLightbox){closeLightbox(true);return}
  closeTransientOverlays();
  const id=pathSelection();
  if(!id&&history.state?.draft)history.replaceState({sbNav:'list'},'',boardPath('/'));else if(history.state?.sbLightbox||history.state?.sbFilePreview){
    const cleanState={...history.state};
    delete cleanState.sbLightbox;
    delete cleanState.sbFilePreview;
    history.replaceState(cleanState,'',location.pathname+location.search)
  }
  if(id!==selected||!!draft)select(id,!!id);
  refresh()
}
