// Runtime bridge between legacy scripts and Tatai.approvals (web/src/approvals/).

if(typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.bindLegacy==='function'){
  Tatai.approvals.bindLegacy({
    copyText:text=>(typeof copyText==='function'?copyText(text):Promise.resolve(false)),
    onSessionsChanged:()=>{if(typeof refresh==='function')refresh()},
    onTaskPermissionChanged:(sessionId,updated)=>{
      const task=Array.isArray(tasks)?tasks.find(x=>x.session_id===sessionId):null;
      if(task&&updated){
        if(updated.permission_tier)task.permission_tier=updated.permission_tier;
        task.permission_override=updated.permission_override??null;
        if(updated.endpoint)task.endpoint=updated.endpoint
      }
      if(typeof listSignature!=='undefined')listSignature='';
      if(typeof renderList==='function')renderList();
      if(typeof showTask==='function'&&selected===sessionId)showTask()
    },
    onDraftPermissionsLoaded:()=>{
      if(typeof draft!=='undefined'&&draft&&!selected){
        if(typeof renderDraftIntro==='function')renderDraftIntro();
        if(typeof renderDraftComposer==='function')renderDraftComposer()
      }
    },
    onBeforePermissionOpen:()=>{if(typeof closeSettings==='function')closeSettings()},
    onFocusPrompt:()=>{
      const promptEl=typeof $==='function'?$('prompt'):null;
      promptEl?.focus?.();
      promptEl?.scrollIntoView?.({block:'nearest'})
    }
  });
  Tatai.approvals.loadPermissions()
}
