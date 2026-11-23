// Showing the selected task: header, actions and composer.

function showTask(){
  const task=tasks.find(x=>x.session_id===selected);
  if(!selected){
    if(draft){renderDraft();return}
    $('detail-head').hidden=true;
    $('composer-area').hidden=true;
    if(typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.hidePermissionControl==='function')Tatai.approvals.hidePermissionControl();
    return
  }
  $('detail-head').hidden=false;
  $('composer-area').hidden=false;
  const cleanTitle=typeof cleanTaskTitle==='function'?cleanTaskTitle(task):(task?.title||'正在读取任务…');
  $('detail-title').textContent=(task?.project_name?task.project_name+' · ':'')+(task?cleanTitle:'正在读取任务…');
  $('detail-id').textContent=selected.slice(0,8);
  const pendingCount=Number(task?.pending_approvals||0);
  $('detail-status').textContent=pendingCount>0?uiText('status.pendingApprovalsBadge','待审批（{count}）',{count:pendingCount}):taskStatusLabel(task,true);
  $('detail-status').className='status '+(task?.needs_approval||pendingCount>0||task?.awaiting?'approval':task?.status==='running'?'running':'');
  $('detail-usage').textContent=usageText(task);
  const pinSupported=typeof Tatai==='undefined'||!Tatai.capabilities||Tatai.capabilities.get().pin!==false;
  const pinBtn=$('pin-task');
  if(pinBtn){
    const pinned=!!task?.pinned;
    pinBtn.hidden=!task||!pinSupported;
    pinBtn.setAttribute('aria-pressed',String(pinned));
    pinBtn.classList?.toggle('is-pinned',pinned);
    pinBtn.textContent=pinned?uiText('detail.unpin','已置顶'):uiText('detail.pin','置顶');
    pinBtn.title=pinned?uiText('detail.unpinTitle','取消置顶此会话'):uiText('detail.pinTitle','置顶此会话')
  }
  const searchBtn=$('chat-search-toggle');
  if(searchBtn)searchBtn.hidden=!task;
  if($('final-only-btn'))$('final-only-btn').hidden=false;
  if($('detail-more-wrap'))$('detail-more-wrap').hidden=false;
  if($('detail-archive-btn')){
    $('detail-archive-btn').textContent=task?.board_archived?uiText('sidebar.unarchive','取消归档'):'归档此会话';
    $('detail-archive-btn').disabled=!task
  }
  $('open-app').href='codex://threads/'+encodeURIComponent(selected);
  renderComposer(task);
}
