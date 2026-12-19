// Showing the selected task: header, actions, inline rename and composer.

let titleEditSessionId=null,titleEditError='',titleEditRequestId=0;
const ARCHIVE_BINDING_UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const archiveBindingBySession=new Map();
let archiveBindingRequest=null;

function archiveBindingKey(id,task){
  if(!id||(typeof draft!=='undefined'&&draft)||task?.is_draft_creating||task?.is_repo_integrator
    ||(typeof isShareGuest==='function'&&isShareGuest()))return null;
  const scope=typeof activeComputerScope==='function'?activeComputerScope():'';
  return scope+id
}

function safeArchiveBindingUrl(raw){
  if(typeof raw!=='string')return null;
  const value=raw.trim();
  if(!/^https?:\/\/[^\s/\\?#]/i.test(value))return null;
  try{
    const url=new URL(value);
    return (url.protocol==='http:'||url.protocol==='https:')&&url.hostname?url.href:null
  }catch(e){return null}
}

function renderDetailArchiveBinding(binding){
  const el=$('detail-archive-binding');
  if(!el)return;
  const title=binding?.title;
  if(!title){
    if(!el.hidden||el.dataset.sig){
      el.hidden=true;
      el.textContent='';
      delete el.dataset.sig
    }
    return
  }
  const url=safeArchiveBindingUrl(binding.url);
  const sig=JSON.stringify([title,url]);
  if(el.dataset.sig===sig)return;
  const chip=document.createElement(url?'a':'span');
  chip.className=url?'detail-archive-binding-link':'detail-archive-binding-chip';
  chip.title='问题档案：'+title+(url?'（点击打开）':'');
  if(url){
    chip.href=url;
    chip.target='_blank';
    chip.rel='noopener noreferrer'
  }
  const label=document.createElement('span');
  label.className='detail-archive-binding-label';
  label.textContent='问题档案 ·';
  const name=document.createElement('span');
  name.className='detail-archive-binding-name';
  name.textContent=title;
  chip.appendChild(label);
  chip.appendChild(name);
  el.textContent='';
  el.appendChild(chip);
  el.dataset.sig=sig;
  el.hidden=false
}

function abortArchiveBindingFetch(){
  archiveBindingRequest?.abort();
  archiveBindingRequest=null
}

function clearArchiveBindings(){
  archiveBindingBySession.clear();
  renderDetailArchiveBinding(null)
}

async function refreshArchiveBinding({force=false}={}){
  const id=selected;
  const findTask=()=>typeof tasks!=='undefined'?tasks.find(x=>x.session_id===id):null;
  const key=archiveBindingKey(id,findTask());
  const uuidPattern=typeof idPattern !== 'undefined' && idPattern ? idPattern : ARCHIVE_BINDING_UUID_RE;
  if(!key||!uuidPattern.test(id)){
    abortArchiveBindingFetch();
    renderDetailArchiveBinding(null);
    return
  }
  if(force)abortArchiveBindingFetch();
  if(typeof fetchBoardJson!=='function')return;
  const cached=archiveBindingBySession.get(key);
  if(archiveBindingRequest||(!force&&cached&&Date.now()<cached.expiresAt))return;
  const generation=typeof selectionGeneration==='number'?selectionGeneration:0;
  const epoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const controller=typeof AbortController==='function'?new AbortController():{
    signal:{aborted:false},
    abort(){this.signal.aborted=true}
  };
  archiveBindingRequest=controller;
  let binding=null;
  try{
    const data=await fetchBoardJson('/api/sessions/'+id+'/archive-binding',{signal:controller.signal});
    const title=typeof data?.binding?.title==='string'?data.binding.title.trim():'';
    if(data?.ok===true&&data.bound===true&&title)binding={title,url:safeArchiveBindingUrl(data.binding.url)}
  }catch(e){
    // The extension is optional, including when a remote board lacks this route.
  }finally{
    if(archiveBindingRequest===controller)archiveBindingRequest=null
  }
  if(controller.signal.aborted||selected!==id||key!==archiveBindingKey(id,findTask())
    ||(typeof selectionGeneration==='number'&&generation!==selectionGeneration)
    ||(typeof currentComputerEpoch==='function'&&epoch!==currentComputerEpoch()))return;
  archiveBindingBySession.set(key,{binding,expiresAt:Date.now()+(binding?15000:5000)});
  if(typeof showTask==='function'&&(cached?.binding?.title!==binding?.title||cached?.binding?.url!==binding?.url))showTask()
}

function syncTitleEditorUI(task){
  const pending=!!task&&typeof sessionMutationBusy==='function'&&sessionMutationBusy(pendingTitleOverrides,task.session_id);
  const isDraft=typeof draft!=='undefined'&&!!draft;
  const editing=!!(task&&!isDraft&&titleEditSessionId&&titleEditSessionId===task.session_id);
  const head=$('detail-head');
  const wrap=$('detail-title-wrap');
  const titleEl=$('detail-title');
  const renameBtn=$('rename-task-inline');
  const editor=$('detail-title-editor');
  const projEl=$('detail-title-proj');
  const resetBtn=$('detail-title-reset');
  const errEl=$('detail-title-error');
  const moreRenameBtn=$('detail-rename-btn');
  if(wrap)wrap.classList?.toggle?.('is-editing',editing);
  if(head)head.classList?.toggle?.('is-editing-title',editing);
  if(titleEl)titleEl.hidden=editing;
  if(renameBtn){
    renameBtn.hidden=!task||isDraft||editing;
    renameBtn.disabled=pending;
    renameBtn.classList?.toggle?.('is-action-busy',pending)
  }
  if(editor)editor.hidden=!editing;
  if(moreRenameBtn)moreRenameBtn.disabled=!task||isDraft||pending;
  if(editing){
    if(projEl){
      const proj=String(task.project_name||'').trim();
      projEl.textContent=proj?proj+' ·':'';
      projEl.hidden=!proj
    }
    if(resetBtn)resetBtn.hidden=!task.custom_title;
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
  if(!task||sessionMutationBusy(pendingTitleOverrides,task.session_id))return;
  if(typeof closeDetailMore==='function')closeDetailMore();
  if(typeof cancelRowTitleEdit==='function')cancelRowTitleEdit(true);
  titleEditRequestId++;
  titleEditSessionId=task.session_id;
  const failed=failedSessionTitleDrafts.get(archiveOverrideKey(archiveScope(),task.session_id));
  titleEditError=failed?.error||'';
  const input=$('detail-title-input');
  if(input){
    const initial=typeof initialCustomTitleDraft==='function'
      ?initialCustomTitleDraft(task)
      :(typeof task.custom_title==='string'&&task.custom_title.trim()
        ?task.custom_title.trim()
        :(typeof cleanTaskTitle==='function'?cleanTaskTitle(task):String(task.title||'').trim()));
    input.value=failed?.value??initial
  }
  syncTitleEditorUI(task);
  if(input){
    input.focus?.();
    if(!failed)input.select?.()
  }
}

function cancelTitleEdit(rerender=true){
  const hadEdit=!!titleEditSessionId;
  titleEditRequestId++;
  titleEditSessionId=null;
  titleEditError='';
  if(!hadEdit&&!rerender)return;
  const task=selected?tasks.find(x=>x.session_id===selected):null;
  syncTitleEditorUI(task)
}

function saveCustomTitle(id,nextTitle){
  let requestId;
  return persistSessionCustomTitle(id,nextTitle,{
    draft:$('detail-title-input')?.value??nextTitle,
    onStart:()=>{
      cancelTitleEdit(true);
      requestId=titleEditRequestId
    },
    onError:()=>{
      if(selected===id&&requestId===titleEditRequestId)startTitleEdit()
    },
  })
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

function supportsAutoDeployToggle(task){
  const guest=typeof isShareGuest==='function'&&isShareGuest();
  return !guest&&!!task&&!task.is_draft_creating&&task.provider!=='trae'&&
    task.is_repo_integrator!==true&&task.main_readonly!==true&&task.worktree?.managed_by_tower===true&&
    !['creating','cleaned','orphaned'].includes(task.worktree.status)
}

function showTask(){
  const task=tasks.find(x=>x.session_id===selected);
  if(typeof Tatai!=='undefined'){
    Tatai.schedules?.syncSessionButton(draft?null:task);
    Tatai.schedules?.syncSessionWatches?.(draft?null:task,typeof refresh==='function'?refresh:undefined)
  }
  if(!selected){
    renderDetailArchiveBinding(null);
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
  const bindingKey=archiveBindingKey(selected,task);
  renderDetailArchiveBinding(bindingKey?archiveBindingBySession.get(bindingKey)?.binding:null);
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
    pinBtn.disabled=!!task&&typeof sessionMutationBusy==='function'&&sessionMutationBusy(pendingPinOverrides,task.session_id);
    pinBtn.classList?.toggle('is-action-busy',pinBtn.disabled);
    pinBtn.setAttribute('aria-busy',String(pinBtn.disabled));
    const pinLabelEl=typeof pinBtn.querySelector==='function'?pinBtn.querySelector('.sr-only'):null;
    if(pinLabelEl)pinLabelEl.textContent=pinLabel;
    else pinBtn.textContent=pinLabel;
    pinBtn.title=pinTip
  }
  const autoDeployBtn=$('auto-deploy-toggle');
  if(autoDeployBtn){
    const visible=supportsAutoDeployToggle(task);
    const enabled=task?.worktree?.auto_deploy_after_merge!==false;
    const busy=visible&&sessionMutationBusy(pendingAutoDeployOverrides,task.session_id);
    const label=!enabled?'合回后自动部署：已关闭（点击开启；仅在明确要求或手动操作时部署）'
      :task?.worktree?.auto_merge_on_complete===false
        ?'合回后自动部署：已开启（当前未开启自动合回，手动合并时默认勾选部署；点击关闭）'
        :'合回后自动部署：已开启（点击关闭；本会话代码合回主干后将自动触发部署）';
    autoDeployBtn.hidden=!visible;
    autoDeployBtn.disabled=busy;
    autoDeployBtn.classList.toggle('is-enabled',enabled);
    autoDeployBtn.classList.toggle('is-action-busy',busy);
    autoDeployBtn.setAttribute('aria-busy',String(busy));
    autoDeployBtn.setAttribute('aria-pressed',String(enabled));
    autoDeployBtn.setAttribute('aria-label',label);
    autoDeployBtn.title=label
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
    const roleCount=task?.team?.roles?.length||task?.team?.role_count||0;
    const reopen=!!(task?.team_resume_config||task?.has_team_resume_config);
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
  if(typeof conversationScroller!=='undefined')conversationScroller?.keepBottomIfNear?.()
}
