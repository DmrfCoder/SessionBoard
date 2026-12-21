// Event wiring for sidebar search, detail pin toggle, in-conversation search, and keyboard shortcuts.

{
  const taskSearchWrap=$('sidebar-search'),taskSearchToggle=$('task-search-toggle'),taskSearchInput=$('task-search'),taskSearchClear=$('task-search-clear');
  const taskSearchCancel=$('task-search-cancel');
  const taskSearchSidebar=taskSearchWrap?.closest?.('.sidebar');
  const taskSearchMobile=typeof matchMedia==='function'?matchMedia('(max-width:760px)'):null;
  let taskSearchBlurTimer=0;
  function syncTaskSearchVisibility(open){
    if(taskSearchWrap)taskSearchWrap.hidden=!open;
    taskSearchSidebar?.classList.toggle('is-search-open',open);
    if(taskSearchToggle){
      taskSearchToggle.setAttribute('aria-expanded',String(!!open));
      taskSearchToggle.classList?.toggle?.('is-open',!!open);
    }
  }
  function openTaskSearch(selectText=true){
    clearTimeout(taskSearchBlurTimer);
    syncTaskSearchVisibility(true);
    if(taskSearchInput){
      taskSearchInput.focus?.();
      if(selectText)taskSearchInput.select?.();
    }
  }
  function cancelTaskSearch(){
    taskSearchInput?.blur?.();
    clearTimeout(taskSearchBlurTimer);
    if(taskSearchInput){
      taskSearchInput.value='';
      setTaskSearch('');
    }
    syncTaskSearchVisibility(false);
    taskSearchToggle?.focus?.({preventScroll:true});
  }
  if(taskSearchToggle){
    taskSearchToggle.addEventListener('click',()=>{
      const isOpen=taskSearchWrap?!taskSearchWrap.hidden:false;
      if(isOpen){
        cancelTaskSearch();
      }else{
        openTaskSearch(true);
      }
    });
  }
  taskSearchCancel?.addEventListener('click',cancelTaskSearch);
  if(taskSearchInput){
    const syncPlaceholder=()=>{
      taskSearchInput.placeholder=taskSearchMobile?.matches?'搜索会话、内容或项目':uiText('sidebar.searchPlaceholder','搜索标题、消息内容、项目或 ID（/）');
    };
    syncPlaceholder();
    taskSearchMobile?.addEventListener?.('change',syncPlaceholder);
    taskSearchInput.addEventListener('input',()=>{
      if(taskSearchInput.value)syncTaskSearchVisibility(true);
      setTaskSearch(taskSearchInput.value);
    });
    taskSearchInput.addEventListener('blur',()=>{
      if(!taskSearchMobile?.matches&&!taskSearchInput.value.trim()){
        clearTimeout(taskSearchBlurTimer);
        taskSearchBlurTimer=setTimeout(()=>{
          if(!taskSearchMobile?.matches&&!taskSearchInput.value.trim())syncTaskSearchVisibility(false);
        },140);
      }
    });
    taskSearchInput.addEventListener('keydown',event=>{
      if(event.key==='Escape'){
        if(taskSearchMobile?.matches){
          event.preventDefault();
          cancelTaskSearch();
        }else if(taskSearchInput.value){
          event.preventDefault();
          taskSearchInput.value='';
          setTaskSearch('')
        }else{
          taskSearchInput.blur?.();
          syncTaskSearchVisibility(false)
        }
      }
    })
  }
  if(taskSearchClear){
    taskSearchClear.addEventListener('click',()=>{
      if(taskSearchInput){
        taskSearchInput.value='';
        taskSearchInput.focus?.()
      }
      setTaskSearch('')
    })
  }

  $('mark-read-task')?.addEventListener('click',()=>{
    const task=tasks.find(x=>x.session_id===selected);
    if(!task?.unread||(typeof isShareGuest==='function'&&isShareGuest()))return;
    if(runningRecentFinished.has(task.session_id))dismissRunningRecentFinished(task.session_id);
    else markRead(task.session_id)
  });

  const pinTaskBtn=$('pin-task');
  if(pinTaskBtn){
    pinTaskBtn.addEventListener('click',()=>{
      const task=tasks.find(x=>x.session_id===selected);
      if(!task)return;
      setPinned(task.session_id,!task.pinned)
    })
  }

  $('auto-deploy-toggle')?.addEventListener('click',()=>{
    const task=tasks.find(x=>x.session_id===selected);
    if(!supportsAutoDeployToggle(task))return;
    setWorktreeAutoDeploy(task.session_id,task.worktree.auto_deploy_after_merge===false)
  });

  const chatSearchToggle=$('chat-search-toggle');
  const chatSearchInput=$('chat-search-input');
  const chatSearchPrev=$('chat-search-prev');
  const chatSearchNext=$('chat-search-next');
  const chatSearchClose=$('chat-search-close');
  if(chatSearchToggle){
    chatSearchToggle.addEventListener('click',()=>{
      if(chatSearchOpen)closeChatSearch(false);
      else openChatSearch(true)
    })
  }
  if(chatSearchInput){
    chatSearchInput.placeholder=uiText('conversation.searchPlaceholder','在当前对话中搜索…');
    chatSearchInput.addEventListener('input',()=>setChatSearchQuery(chatSearchInput.value,{preserveIndex:false,scroll:true}));
    chatSearchInput.addEventListener('keydown',event=>{
      if(event.key==='Enter'){
        event.preventDefault();
        stepChatSearch(event.shiftKey?-1:1)
      }else if(event.key==='Escape'){
        event.preventDefault();
        closeChatSearch(true)
      }
    })
  }
  if(chatSearchPrev)chatSearchPrev.addEventListener('click',()=>stepChatSearch(-1));
  if(chatSearchNext)chatSearchNext.addEventListener('click',()=>stepChatSearch(1));
  if(chatSearchClose)chatSearchClose.addEventListener('click',()=>closeChatSearch(true));

  addEventListener('keydown',event=>{
    if(anyModalOpen())return;
    const key=String(event.key||'');
    if(key==='Escape'&&taskSearchMobile?.matches&&taskSearchWrap&&!taskSearchWrap.hidden&&!$('shell')?.classList.contains('mobile-detail')){
      event.preventDefault();
      cancelTaskSearch();
      return
    }
    if((event.metaKey||event.ctrlKey)&&!event.altKey&&key.toLowerCase()==='k'){
      if(taskSearchInput){
        event.preventDefault();
        openTaskSearch(true)
      }
      return
    }
    if((event.metaKey||event.ctrlKey)&&!event.altKey&&key.toLowerCase()==='f'&&selected){
      event.preventDefault();
      openChatSearch(true);
      return
    }
    if(key==='/'&&!event.metaKey&&!event.ctrlKey&&!event.altKey&&!isEditableTarget(event.target)){
      if(taskSearchInput){
        event.preventDefault();
        openTaskSearch(true)
      }
    }
  })
}
