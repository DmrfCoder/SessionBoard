// Event wiring for sidebar search, detail pin toggle, in-conversation search, and keyboard shortcuts.

{
  const taskSearchInput=$('task-search'),taskSearchClear=$('task-search-clear');
  if(taskSearchInput){
    taskSearchInput.placeholder=uiText('sidebar.searchPlaceholder','搜索标题、项目、目录或 ID（/）');
    taskSearchInput.addEventListener('input',()=>setTaskSearch(taskSearchInput.value));
    taskSearchInput.addEventListener('keydown',event=>{
      if(event.key==='Escape'){
        if(taskSearchInput.value){
          event.preventDefault();
          taskSearchInput.value='';
          setTaskSearch('')
        }else taskSearchInput.blur?.()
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

  const pinTaskBtn=$('pin-task');
  if(pinTaskBtn){
    pinTaskBtn.addEventListener('click',()=>{
      const task=tasks.find(x=>x.session_id===selected);
      if(!task)return;
      setPinned(task.session_id,!task.pinned,pinTaskBtn)
    })
  }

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
    if((event.metaKey||event.ctrlKey)&&!event.altKey&&key.toLowerCase()==='k'){
      if(taskSearchInput){
        event.preventDefault();
        taskSearchInput.focus?.();
        taskSearchInput.select?.()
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
        taskSearchInput.focus?.();
        taskSearchInput.select?.()
      }
    }
  })
}
