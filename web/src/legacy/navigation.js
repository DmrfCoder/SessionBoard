// Task selection and the two-level mobile navigation stack.

function pathSelection(){
  const path=location.pathname.slice(boardBase.length).match(/^\/tasks\/([^/]+)$/);
  const id=path?.[1]||new URLSearchParams(location.search).get('task');
  return idPattern.test(id||'')?id:null
}

function select(id,markAsRead=false,opts=null){
  const prevPhotoKey=selected||(draft?'new:'+(draft.root||''):null);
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
  syncFailed=false;
  staleSince=0;
  shownStamp=null;
  fullReload=false;
  if(typeof messagesLoading!=='undefined')messagesLoading=false;
  if(typeof sessionInitialSyncPending!=='undefined')sessionInitialSyncPending=false;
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
  if(selected!==id){
    if(selected)promptDrafts.save(selected,$('prompt').value);
    $('prompt').value=id?promptDrafts.load(id):''
  }
  selected=id;
  if(prevPhotoKey!==id){
    if(typeof switchPendingPhotos==='function')switchPendingPhotos(prevPhotoKey,id);
    else clearPendingPhotos()
  }
  finalOnly=!!id&&localStorage.getItem(finalOnlyKey+id)==='true';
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
  renderQuestions();
  chosenModel='';
  chosenEffort='';
  settingsSignature='';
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
    const task=Array.isArray(tasks)?tasks.find(x=>x.session_id===id)||null:null;
    if(task&&Array.isArray(task.pending_outbox)&&task.pending_outbox.length&&typeof reconcileOutbox==='function')reconcileOutbox(id,task.pending_outbox);
    const gen=selectionGeneration;
    showCachedConversation(id,gen);
    showTask();
    const skipFresh=Boolean(
      opts?.skipNetworkIfFresh
      && shownRevision>=0
      && task?.content_stamp
      && shownStamp===task.content_stamp
    );
    const needInteractiveSync=Boolean(
      !skipFresh
      || task?.status==='running'
      || task?.awaiting
      || task?.needs_approval
      || task?.needs_input
      || (Array.isArray(task?.pending_outbox)&&task.pending_outbox.length>0)
    );
    if(!skipFresh||task?.status==='running'){
      if(typeof sessionInitialSyncPending!=='undefined')sessionInitialSyncPending=true;
      refreshMessages();
    }else if(typeof showSync==='function')showSync();
    if(needInteractiveSync){
      refreshFollowup();
      refreshQuestions();
    }
    if(!(typeof isShareGuest==='function'&&isShareGuest())){
      if(needInteractiveSync)refreshConfirmation();
      if(typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.selectSession==='function')Tatai.approvals.selectSession(id,task);
    }
  }else{
    if(typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.selectSession==='function')Tatai.approvals.selectSession(null,null);
    if(typeof showSync==='function')showSync();
    messages.replaceChildren(empty('请选择左侧任务'));showTask()
  }
}

// Two-level mobile navigation stack: [List] <-> [List, Detail|Draft].
let backPending=false,backFallbackTimer=0;

function initNavigation(){
  const initialId=pathSelection(),preservedFromList=history.state?.sbNav==='detail'&&history.state?.fromList===true&&history.length>1;
  const detailUrl=location.pathname+location.search;
  const mobile=typeof isMobileLayout==='function'&&isMobileLayout();
  if(initialId&&mobile&&!preservedFromList){
    history.replaceState({sbNav:'list',syntheticBase:true},'',boardPath('/'));
    history.pushState({sbNav:'detail',fromList:true,taskId:initialId},'',detailUrl)
  }else{
    history.replaceState(initialId?{sbNav:'detail',fromList:preservedFromList,taskId:initialId}:{sbNav:'list'},'',detailUrl)
  }
  select(initialId,!!initialId)
}

function exitMobileBoard(){
  closeTransientOverlays();
  const win=typeof window!=='undefined'?window:null;
  try{if(win?.h5sdk?.biz?.navigation?.close){win.h5sdk.biz.navigation.close();return}}catch(e){}
  try{if(win?.tt?.closeWindow){win.tt.closeWindow();return}}catch(e){}
  try{if(win?.Lark?.closeWindow){win.Lark.closeWindow();return}}catch(e){}
  try{if(win?.WeixinJSBridge?.call){win.WeixinJSBridge.call('closeWindow');return}}catch(e){}
  try{if(win&&typeof win.close==='function')win.close()}catch(e){}
  if(typeof setTimeout==='function'){
    setTimeout(()=>{
      if(typeof document!=='undefined'&&document.hidden)return;
      const syncEl=typeof $==='function'?$('sync-state'):null;
      if(!syncEl)return;
      syncEl.textContent='当前容器限制网页自动关闭，请点击顶部原生 × 退出';
      syncEl.className='sync-state';
      syncEl.hidden=false;
      setTimeout(()=>{
        if(syncEl.textContent==='当前容器限制网页自动关闭，请点击顶部原生 × 退出'){
          syncEl.hidden=true;
          if(typeof showSync==='function')showSync()
        }
      },2600)
    },220)
  }
}

function navigateToTask(id,markAsRead=true){
  if(!id){navigateBackToList();return}
  backPending=false;
  clearTimeout(backFallbackTimer);
  const url=boardPath('/?task='+encodeURIComponent(id));
  if(selected===id&&!draft){
    if(typeof cancelRowTitleEdit==='function')cancelRowTitleEdit(true);
    if(location.pathname+location.search!==url||history.state?.sbNav!=='detail')history.replaceState({sbNav:'detail',fromList:isMobileLayout()&&!!history.state?.fromList,taskId:id},'',url);
    if(isMobileLayout()){saveListScroll();$('shell').classList.add('mobile-detail')}
    const task=tasks.find(x=>x.session_id===id);
    if(task&&typeof Tatai!=='undefined'&&Tatai.tabBadge&&typeof Tatai.tabBadge.setPageTitle==='function'){
      const clean=(typeof cleanTaskTitle==='function'?cleanTaskTitle(task):String(task.title||'').trim())||String(task.title||'').trim();
      const navTitle=(task.project_name?task.project_name+' · ':'')+clean;
      if(navTitle)Tatai.tabBadge.setPageTitle(navTitle);
    }
    if(task&&Array.isArray(task.pending_outbox)&&task.pending_outbox.length&&typeof reconcileOutbox==='function'){
      if(reconcileOutbox(id,task.pending_outbox)&&typeof renderConversation==='function')renderConversation()
    }
    if(markAsRead){
      if(task?.unread&&task.status==='completed')markRead(id)
    }
    if(typeof refreshMessages==='function')refreshMessages();
    if(typeof refreshFollowup==='function')refreshFollowup();
    return
  }
  if(typeof cancelRowTitleEdit==='function')cancelRowTitleEdit(false);
  const mobile=isMobileLayout(),inDetail=!!selected||!!draft||history.state?.sbNav==='detail';
  if(mobile&&!inDetail)history.pushState({sbNav:'detail',fromList:true,taskId:id},'',url);else history.replaceState({sbNav:'detail',fromList:mobile&&!!history.state?.fromList,taskId:id},'',url);
  select(id,markAsRead)
}

function navigateToDraft(preset){
  backPending=false;
  clearTimeout(backFallbackTimer);
  if(typeof cancelRowTitleEdit==='function')cancelRowTitleEdit(false);
  const url=boardPath('/'),mobile=isMobileLayout(),inDetail=!!selected||!!draft||history.state?.sbNav==='detail';
  if(mobile&&!inDetail)history.pushState({sbNav:'detail',fromList:true,draft:true},'',url);else history.replaceState({sbNav:'detail',fromList:mobile&&!!history.state?.fromList,draft:true},'',url);
  startDraft(preset)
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
