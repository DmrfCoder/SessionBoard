// Showing the selected task: header, actions and composer.

function showTask(){
  const task=tasks.find(x=>x.session_id===selected);
  if(!selected){
    if(draft){renderDraft();return}
    $('detail-head').hidden=true;
    $('composer-area').hidden=true;
    return
  }
  $('detail-head').hidden=false;
  $('composer-area').hidden=false;
  $('detail-title').textContent=(task?.project_name||uiText('sidebar.localTask','本地任务'))+'-'+(task?.title||'正在读取任务…');
  $('detail-id').textContent=selected.slice(0,8);
  $('detail-status').textContent=taskStatusLabel(task,true);
  $('detail-status').className='status '+(task?.needs_approval||task?.awaiting?'approval':task?.status==='running'?'running':'');
  $('detail-usage').textContent=usageText(task);
  const pinBtn=$('pin-task');
  if(pinBtn){
    const pinned=!!task?.pinned;
    pinBtn.hidden=!task;
    pinBtn.setAttribute('aria-pressed',String(pinned));
    pinBtn.classList?.toggle('is-pinned',pinned);
    pinBtn.textContent=pinned?uiText('detail.unpin','已置顶'):uiText('detail.pin','置顶');
    pinBtn.title=pinned?uiText('detail.unpinTitle','取消置顶此会话'):uiText('detail.pinTitle','置顶此会话')
  }
  const searchBtn=$('chat-search-toggle');
  if(searchBtn)searchBtn.hidden=!task;
  $('open-app').href='codex://threads/'+encodeURIComponent(selected);
  renderComposer(task);
}
