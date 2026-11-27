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
    $('detail-head').hidden=true;
    $('composer-area').hidden=true;
    if(typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.hidePermissionControl==='function')Tatai.approvals.hidePermissionControl();
    return
  }
  if(titleEditSessionId&&titleEditSessionId!==selected)cancelTitleEdit(false);
  $('detail-head').hidden=false;
  $('composer-area').hidden=false;
  const cleanTitle=typeof cleanTaskTitle==='function'?cleanTaskTitle(task):(task?.title||'正在读取任务…');
  const fullTitle=(task?.project_name?task.project_name+' · ':'')+(task?cleanTitle:'正在读取任务…');
  $('detail-title').textContent=fullTitle;
  $('detail-title').title=task?fullTitle+'（'+uiText('detail.renameDblClickTitle','双击重命名会话')+'）':'';
  syncTitleEditorUI(task);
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
  const teamBtn=$('team-mode-btn');
  if(teamBtn){
    const isTeam=!!task?.team?.enabled;
    teamBtn.hidden=!task||task.provider==='trae';
    teamBtn.setAttribute('aria-pressed',String(isTeam));
    teamBtn.textContent=isTeam?('协同编队 ('+(task.team.roles?.length||0)+')'):'开启多 Agent';
    teamBtn.title=isTeam?'点击调整当前会话的角色编队、模型或动态拉入新角色':'将当前单模型会话无感升级为跨宿主多 Agent 协同会话'
  }
  if($('final-only-btn'))$('final-only-btn').hidden=false;
  if($('detail-more-wrap'))$('detail-more-wrap').hidden=false;
  if($('detail-archive-btn')){
    $('detail-archive-btn').textContent=task?.board_archived?uiText('sidebar.unarchive','取消归档'):'归档此会话';
    $('detail-archive-btn').disabled=!task
  }
  $('open-app').href='codex://threads/'+encodeURIComponent(selected);
  renderComposer(task);
}
