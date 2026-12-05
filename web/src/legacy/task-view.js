// Showing the selected task: header, actions, inline rename and composer.

let titleEditSessionId=null,titleEditSaving=false,titleEditError='',titleEditRequestId=0;

function syncTitleEditorUI(task){
  const isDraft=typeof draft!=='undefined'&&!!draft;
  const editing=!!(task&&!isDraft&&titleEditSessionId&&titleEditSessionId===task.session_id);
  const head=$('detail-head');
  const wrap=$('detail-title-wrap');
  const titleEl=$('detail-title');
  const renameBtn=$('rename-task-inline');
  const editor=$('detail-title-editor');
  const projEl=$('detail-title-proj');
  const input=$('detail-title-input');
  const saveBtn=$('detail-title-save');
  const cancelBtn=$('detail-title-cancel');
  const resetBtn=$('detail-title-reset');
  const errEl=$('detail-title-error');
  const moreRenameBtn=$('detail-rename-btn');
  if(wrap)wrap.classList?.toggle?.('is-editing',editing);
  if(head)head.classList?.toggle?.('is-editing-title',editing);
  if(titleEl)titleEl.hidden=editing;
  if(renameBtn)renameBtn.hidden=!task||isDraft||editing;
  if(editor)editor.hidden=!editing;
  if(moreRenameBtn)moreRenameBtn.disabled=!task||isDraft;
  if(editing){
    if(projEl){
      const proj=String(task.project_name||'').trim();
      projEl.textContent=proj?proj+' ·':'';
      projEl.hidden=!proj
    }
    if(input)input.disabled=titleEditSaving;
    if(saveBtn){
      saveBtn.disabled=titleEditSaving;
      saveBtn.textContent=titleEditSaving?uiText('detail.renaming','保存中…'):uiText('common.save','保存')
    }
    if(cancelBtn)cancelBtn.disabled=titleEditSaving;
    if(resetBtn){
      resetBtn.hidden=!task.custom_title;
      resetBtn.disabled=titleEditSaving
    }
    if(errEl){
      errEl.textContent=titleEditError;
      errEl.hidden=!titleEditError
    }
  }else if(errEl){
    errEl.textContent='';
    errEl.hidden=true
  }
}

function startTitleEdit(){
  if((typeof draft!=='undefined'&&draft)||!selected)return;
  const task=tasks.find(x=>x.session_id===selected);
  if(!task)return;
  if(typeof closeDetailMore==='function')closeDetailMore();
  if(typeof cancelRowTitleEdit==='function')cancelRowTitleEdit(true);
  titleEditRequestId++;
  titleEditSessionId=task.session_id;
  titleEditSaving=false;
  titleEditError='';
  const input=$('detail-title-input');
  if(input){
    const initial=typeof initialCustomTitleDraft==='function'
      ?initialCustomTitleDraft(task)
      :(typeof task.custom_title==='string'&&task.custom_title.trim()
        ?task.custom_title.trim()
        :(typeof cleanTaskTitle==='function'?cleanTaskTitle(task):String(task.title||'').trim()));
    input.value=initial
  }
  syncTitleEditorUI(task);
  if(input){
    input.focus?.();
    input.select?.()
  }
}

function cancelTitleEdit(rerender=true){
  const hadEdit=!!titleEditSessionId||titleEditSaving||!!titleEditError;
  titleEditRequestId++;
  titleEditSessionId=null;
  titleEditSaving=false;
  titleEditError='';
  if(!hadEdit&&!rerender)return;
  const task=selected?tasks.find(x=>x.session_id===selected):null;
  syncTitleEditorUI(task)
}

async function saveCustomTitle(sessionId,nextTitle){
  const id=sessionId;
  if(!id||titleEditSaving)return false;
  const reqId=++titleEditRequestId;
  titleEditSaving=true;
  titleEditError='';
  const currentTask=tasks.find(x=>x.session_id===selected);
  syncTitleEditorUI(currentTask);
  try{
    await persistSessionCustomTitle(id,nextTitle);
    if(reqId===titleEditRequestId){
      titleEditSaving=false;
      titleEditSessionId=null;
      titleEditError=''
    }
    if(typeof listSignature!=='undefined')listSignature='';
    if(typeof renderList==='function')renderList();
    if(selected===id||reqId===titleEditRequestId)showTask();
    return true
  }catch(e){
    if(reqId===titleEditRequestId){
      titleEditSaving=false;
      titleEditError=uiText('detail.renameFailed','重命名失败：{error}',{error:e?.message||'请稍后重试'});
      syncTitleEditorUI(tasks.find(x=>x.session_id===selected))
    }
    return false
  }
}

function submitTitleEdit(){
  if(!titleEditSessionId||titleEditSessionId!==selected)return;
  const input=$('detail-title-input');
  saveCustomTitle(titleEditSessionId,input?input.value:'')
}

function resetTitleEdit(){
  if(!titleEditSessionId||titleEditSessionId!==selected)return;
  saveCustomTitle(titleEditSessionId,'')
}

function showTask(){
  const task=tasks.find(x=>x.session_id===selected);
  if(!selected){
    cancelTitleEdit(false);
    if(draft){renderDraft();return}
    if(typeof renderWorktreeDetail==='function')renderWorktreeDetail(null);
    $('detail-head').hidden=true;
    $('composer-area').hidden=true;
    if(typeof renderTeamFlowBar==='function')renderTeamFlowBar(null);
    if(typeof Tatai!=='undefined'&&Tatai.tabBadge&&typeof Tatai.tabBadge.setPageTitle==='function')Tatai.tabBadge.setPageTitle('');
    if(typeof stopLiveTurnTimer==='function')stopLiveTurnTimer();
    if(typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.hidePermissionControl==='function')Tatai.approvals.hidePermissionControl();
    return
  }
  if(titleEditSessionId&&titleEditSessionId!==selected)cancelTitleEdit(false);
  $('detail-head').hidden=false;
  $('composer-area').hidden=false;
  if(typeof renderWorktreeDetail==='function')renderWorktreeDetail(task);
  if(typeof renderTeamFlowBar==='function')renderTeamFlowBar(task);
  const cleanTitle=typeof cleanTaskTitle==='function'?cleanTaskTitle(task):(task?.title||'正在读取任务…');
  const fullTitle=(task?.project_name?task.project_name+' · ':'')+(task?cleanTitle:'正在读取任务…');
  const guest=typeof isShareGuest==='function'&&isShareGuest();
  $('detail-title').textContent=fullTitle;
  $('detail-title').title=(task&&!guest)?fullTitle+'（'+uiText('detail.renameDblClickTitle','双击重命名会话')+'）':'';
  if(typeof Tatai!=='undefined'&&Tatai.tabBadge&&typeof Tatai.tabBadge.setPageTitle==='function'){
    const navTitle=task?fullTitle:'';
    if(navTitle)Tatai.tabBadge.setPageTitle(navTitle);
  }
  syncTitleEditorUI(guest?null:task);
  $('detail-id').textContent=selected.slice(0,8);
  const pendingCount=Number(task?.pending_approvals||0);
  const subs=typeof activeSubagentsOf==='function'?activeSubagentsOf(task):[];
  const staleSec=typeof runningStaleSeconds==='function'?runningStaleSeconds(task,Date.now(),typeof latestServerMessageMs==='function'?latestServerMessageMs(task):0):0;
  const isStalled=staleSec>=(typeof STALE_RUNNING_SECONDS==='number'?STALE_RUNNING_SECONDS:180);
  const statusEl=$('detail-status');
  const formatSubLines=list=>list.map(s=>s.name+(s.summary?'：'+s.summary:'')).join('\n');
  const worktreeWaitStatus=task?.worktree_wait?.status;
  if(worktreeWaitStatus==='waiting'||worktreeWaitStatus==='dispatching'){
    statusEl.textContent=worktreeWaitStatus==='waiting'?'等待主目录空闲':'正在启动';
    statusEl.className='status';
    statusEl.title=''
  }else if(pendingCount>0){
    statusEl.textContent=uiText('status.pendingApprovalsBadge','待审批（{count}）',{count:pendingCount});
    statusEl.className='status approval';
    statusEl.title=''
  }else if(isStalled){
    const fullDuration=typeof staleWaitDuration==='function'?staleWaitDuration(staleSec):Math.floor(staleSec/60)+'分钟';
    statusEl.textContent=uiText('status.stalledDetail','正在执行 · 已等待 {duration}无新输出',{duration:fullDuration});
    statusEl.className='status running stalled';
    const baseTip=uiText('status.stalledTooltip','已超过 3 分钟未产生新步骤，可能正在等待耗时后台命令或系统权限弹窗');
    statusEl.title=subs.length?baseTip+'\n'+formatSubLines(subs):baseTip
  }else if(!task?.needs_approval&&!task?.awaiting&&!task?.status_pending&&!task?.needs_input&&subs.length===1){
    statusEl.textContent=uiText('status.runningSubagentOne','正在执行 · 子代理 {name}',{name:subs[0].name});
    statusEl.className='status running';
    statusEl.title=subs[0].name+(subs[0].summary?'：'+subs[0].summary:'')
  }else if(!task?.needs_approval&&!task?.awaiting&&!task?.status_pending&&!task?.needs_input&&subs.length>1){
    statusEl.textContent=uiText('status.runningSubagentMany','正在执行 · 子代理 {name} 等 {count} 个',{name:subs[0].name,count:subs.length});
    statusEl.className='status running';
    statusEl.title=formatSubLines(subs)
  }else{
    statusEl.textContent=taskStatusLabel(task,true);
    statusEl.className='status '+(task?.needs_approval||task?.awaiting?'approval':task?.status==='running'?'running':'');
    statusEl.title=''
  }
  if(typeof renderDetailUsage==='function')renderDetailUsage(task);
  else $('detail-usage').textContent=usageText(task);
  if(typeof syncLiveTurnTimer==='function')syncLiveTurnTimer();
  const pinSupported=typeof Tatai==='undefined'||!Tatai.capabilities||Tatai.capabilities.get().pin!==false;
  const pinBtn=$('pin-task');
  if(pinBtn){
    const pinned=!!task?.pinned;
    const pinLabel=pinned?uiText('detail.unpin','已置顶'):uiText('detail.pin','置顶');
    const pinTip=pinned?uiText('detail.unpinTitle','取消置顶此会话'):uiText('detail.pinTitle','置顶此会话');
    pinBtn.hidden=guest||!task||!pinSupported;
    pinBtn.setAttribute('aria-pressed',String(pinned));
    pinBtn.setAttribute('aria-label',pinTip);
    pinBtn.classList?.toggle('is-pinned',pinned);
    const pinLabelEl=typeof pinBtn.querySelector==='function'?pinBtn.querySelector('.sr-only'):null;
    if(pinLabelEl)pinLabelEl.textContent=pinLabel;
    else pinBtn.textContent=pinLabel;
    pinBtn.title=pinTip
  }
  const shareBtn=$('share-session-btn');
  if(shareBtn){
    shareBtn.hidden=guest||!task;
  }
  const searchBtn=$('chat-search-toggle');
  if(searchBtn)searchBtn.hidden=!task;
  const teamBtn=$('team-mode-btn');
  if(teamBtn){
    const isTeam=!!task?.team?.enabled;
    const roleCount=task?.team?.roles?.length||0;
    const reopen=!!task?.team_resume_config;
    const teamLabel=isTeam?('协同编队 ('+roleCount+')'):reopen?'重新开启多 Agent':'开启多 Agent';
    const teamTip=isTeam?'点击调整当前会话的角色编队、模型或动态拉入新角色':teamLabel;
    teamBtn.hidden=guest||!task||(task.provider==='trae'&&!isTeam&&!reopen);
    teamBtn.setAttribute('aria-pressed',String(isTeam));
    teamBtn.setAttribute('aria-label',teamLabel);
    const teamLabelEl=typeof teamBtn.querySelector==='function'?teamBtn.querySelector('.sr-only'):null;
    const teamBadgeEl=typeof teamBtn.querySelector==='function'?teamBtn.querySelector('.action-badge'):null;
    if(teamLabelEl)teamLabelEl.textContent=teamLabel;
    else teamBtn.textContent=teamLabel;
    if(teamBadgeEl){
      teamBadgeEl.textContent=roleCount>0?String(roleCount):'';
      teamBadgeEl.hidden=!(isTeam&&roleCount>0);
    }
    teamBtn.title=teamTip
  }
  if($('final-only-btn'))$('final-only-btn').hidden=false;
  if($('detail-more-wrap'))$('detail-more-wrap').hidden=guest;
  if($('detail-archive-btn')){
    $('detail-archive-btn').textContent=task?.board_archived?uiText('sidebar.unarchive','取消归档'):'归档此会话';
    $('detail-archive-btn').disabled=!task
  }
  $('open-app').href='codex://threads/'+encodeURIComponent(selected);
  renderComposer(task);
}
