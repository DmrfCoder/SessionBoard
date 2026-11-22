// One row of the task list: status, icon and times.

// Running: a spinner. Done: a check, green while unread, grey once read.
function taskStatusLabel(task,detail=false){
  if(task?.needs_approval)return uiText('status.needsApproval','待审批');
  if(task?.awaiting==='question')return uiText('status.awaitingQuestion','待回答');
  if(task?.status_pending)return uiText('status.pendingCheck','状态待核对');
  if(task?.status==='running')return detail&&task.needs_input?uiText('status.waitingInput','等待你处理'):uiText('status.running','正在执行');
  if(typeof Tatai!=='undefined'&&Tatai.i18n&&Tatai.i18n.locale!=='zh-CN'&&Tatai.i18n.has?.('status.completed'))return Tatai.i18n.t('status.completed');
  return '已完成'
}

function statusIcon(task){
  const icon=document.createElement('i');
  const state=task.needs_approval||Number(task.pending_approvals)>0||task.awaiting?'approval':task.status_pending?'pending':task.status==='running'?'running':task.unread?'done-unread':'done';
  icon.className='status-icon '+state;
  icon.setAttribute('aria-hidden','true');
  if(state.startsWith('done'))icon.innerHTML='<svg viewBox="0 0 16 16"><circle cx="8" cy="8" r="7" fill="currentColor"/><path d="M4.6 8.3l2.2 2.2 4.6-4.8" fill="none" stroke="#fff" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  return icon
}

function taskRow(task){
  const a=document.createElement('a');
  a.className='task'+(task.session_id===selected?' selected':'')+(task.unread?' unread':'');
  a.href=boardPath('/?task='+encodeURIComponent(task.session_id));
  a.setAttribute('aria-current',task.session_id===selected?'true':'false');
  const top=document.createElement('div');
  top.className='task-top';
  const title=document.createElement('div');
  title.className='task-title';
  title.textContent=(task.project_name||uiText('sidebar.localTask','本地任务'))+'-'+(task.title||uiText('sidebar.untitledTask','未命名任务'));
  const time=document.createElement('span');
  time.className='task-time';
  time.textContent=dateTime.format(new Date((task.last_activity_at||task.updated_at)*1000));
  top.append(title,time);
  const bottom=document.createElement('div');
  bottom.className='task-bottom';
  const pendingApprovals=Number(task.pending_approvals||0);
  const dot=statusIcon(task);
  const status=document.createElement('span');
  status.textContent=pendingApprovals>0&&task.awaiting==='question'?uiText('status.awaitingQuestion','待回答'):taskStatusLabel(task);
  if(pendingApprovals>0&&task.awaiting!=='question')status.hidden=true;
  bottom.append(dot,status);
  if(pendingApprovals>0){
    const badge=document.createElement('span');
    badge.className='approval-badge';
    badge.textContent=uiText('status.pendingApprovalsBadge','待审批（{count}）',{count:pendingApprovals});
    bottom.append(badge)
  }
  if(task.unread){
    const badge=document.createElement('span');
    badge.className='unread-badge';
    badge.textContent=uiText('status.unread','未读');
    bottom.append(badge)
  }
  const id=document.createElement('span');
  id.className='task-id';
  id.textContent='· '+task.session_id.slice(0,8);
  bottom.append(id);
  a.append(top,bottom);
  const usage=usageText(task);
  if(usage){
    const stats=document.createElement('div');
    stats.className='task-stats';
    stats.textContent=usage;
    a.append(stats)
  }
  a.addEventListener('click',event=>{
    if(event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;
    event.preventDefault();
    navigateToTask(task.session_id,true)
  });
  return a
}

function activityTime(task){
  return Number(task.last_activity_at||task.updated_at||task.created_at||0)
}

// When the latest message was sent: fixed while that turn runs, so the list does not reshuffle.
function promptTime(task){
  return Number(task.prompt_at||(task.status==='running'?(task.turn_started_at||task.created_at):0)||activityTime(task))
}
