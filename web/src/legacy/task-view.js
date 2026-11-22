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
  $('detail-title').textContent=(task?.project_name||'本地任务')+'-'+(task?.title||'正在读取任务…');
  $('detail-id').textContent=selected.slice(0,8);
  $('detail-status').textContent=taskStatusLabel(task,true);
  $('detail-status').className='status '+(task?.needs_approval||task?.awaiting?'approval':task?.status==='running'?'running':'');
  $('detail-usage').textContent=usageText(task);
  $('open-app').href='codex://threads/'+encodeURIComponent(selected);
  renderComposer(task);
}
