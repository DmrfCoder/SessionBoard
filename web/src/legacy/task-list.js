// The task list: search, multi-dimensional filters, pinning, explicit archived view, recent, project modes, and mobile swipe.

const listModeKey='board-list-mode',listModeByNodeKey='board-list-mode-by-node',collapsedProjectsKey='board-collapsed-projects',collapsedGroupsKey='board-collapsed-groups',groupExpandOverridesKey='board-group-expand-overrides',selectedGroupKey='board-selected-group';
let listMode='recent',listModeIsAuto=false,groupQuickFilter='all',collapsedProjects=new Set(),collapsedGroups=new Set(),groupExpandOverrides=new Map(),selectedGroupId='',activeSwipeWrap=null;
let rowTitleEditSessionId=null,rowTitleEditDraft='',rowTitleEditError='',rowTitleEditRequestId=0;
let restoredRowTitleInput=null;

function normalizeListModeNodeId(nodeId){
  const raw=String(nodeId||'').trim();
  return raw||'local'
}

function currentListModeNodeId(){
  const id=typeof currentActiveComputerId==='function'?currentActiveComputerId():'';
  return normalizeListModeNodeId(id)
}

function readNodeListModeMap(){
  try{
    const raw=JSON.parse(localStorage.getItem(listModeByNodeKey)||'{}');
    if(raw&&typeof raw==='object'&&!Array.isArray(raw))return raw
  }catch(e){}
  return {}
}

function writeNodeListMode(nodeId,mode){
  const id=normalizeListModeNodeId(nodeId);
  const valid=['recent','project','group'].includes(mode)?mode:'recent';
  try{
    const map=readNodeListModeMap();
    map[id]=valid;
    localStorage.setItem(listModeByNodeKey,JSON.stringify(map));
    if(id==='local')localStorage.setItem(listModeKey,valid)
  }catch(e){}
}

function getExplicitNodeListMode(nodeId=currentListModeNodeId()){
  const id=normalizeListModeNodeId(nodeId);
  const map=readNodeListModeMap();
  if(['recent','project','group'].includes(map[id]))return map[id];
  if(id==='local'){
    try{
      const legacy=localStorage.getItem(listModeKey);
      if(['recent','project','group'].includes(legacy))return legacy
    }catch(e){}
  }
  return ''
}

function isGroupMetaTask(task){
  if(!task)return false;
  const gid=String(task.group_id||'').trim();
  const sk=String(task.source_kind||'').trim().toLowerCase();
  return Boolean(gid||(sk&&sk!=='manual'))
}

function shouldAutoGroupListMode(items){
  const active=(Array.isArray(items)?items:[]).filter(t=>t&&t.is_repo_integrator!==true&&!t.board_archived);
  if(active.length<2)return false;
  const grouped=active.filter(isGroupMetaTask).length;
  return grouped>=2&&(grouped/active.length)>=0.4
}

function restoreNodeListMode(nodeId,items=[],options={}){
  const explicit=getExplicitNodeListMode(nodeId);
  if(explicit){
    listMode=explicit;
    listModeIsAuto=false
  }else if(shouldAutoGroupListMode(items)){
    listMode='group';
    listModeIsAuto=true
  }else{
    listMode='recent';
    listModeIsAuto=true
  }
  if(Object.prototype.hasOwnProperty.call(options,'selectedGroupId'))selectedGroupId=String(options.selectedGroupId||'').trim();
  else selectedGroupId='';
  if(Object.prototype.hasOwnProperty.call(options,'groupQuickFilter')){
    groupQuickFilter=['all','pending','running','unread'].includes(options.groupQuickFilter)?options.groupQuickFilter:'all'
  }else groupQuickFilter='all';
  return listMode
}

function maybeAutoSelectGroupMode(items){
  const nodeId=currentListModeNodeId();
  if(getExplicitNodeListMode(nodeId))return;
  if(listMode==='recent'&&shouldAutoGroupListMode(items)){
    listMode='group';
    listModeIsAuto=true
  }else if(listModeIsAuto&&listMode==='group'&&items.length>0&&!shouldAutoGroupListMode(items)){
    listMode='recent'
  }
}

try{
  const initialExplicit=getExplicitNodeListMode('local');
  if(initialExplicit){listMode=initialExplicit;listModeIsAuto=false}
  collapsedProjects=new Set(JSON.parse(localStorage.getItem(collapsedProjectsKey)||'[]'));
  collapsedGroups=new Set(JSON.parse(localStorage.getItem(collapsedGroupsKey)||'[]'));
  const rawOverrides=JSON.parse(localStorage.getItem(groupExpandOverridesKey)||'{}');
  if(rawOverrides&&typeof rawOverrides==='object'&&!Array.isArray(rawOverrides)){
    for(const [k,v] of Object.entries(rawOverrides)){
      if(typeof v==='boolean')groupExpandOverrides.set(k,v)
    }
  }
  selectedGroupId=String(localStorage.getItem(selectedGroupKey)||'').trim()
}catch(e){}

const PIN_ICON_SVG='<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M9.8 2.2 13.8 6.2 12.6 7.4 11.4 6.7 8.8 9.3 9.4 11.3 8.3 12.4 5.9 10 3 12.9 2.1 12 5 9.1 2.6 6.7 3.7 5.6 5.7 6.2 8.3 3.6 7.6 2.4z" fill="currentColor"/></svg>';

function findRowTitleInput(){
  return list?.querySelector?.('.row-title-input')||(typeof document!=='undefined'&&typeof document.getElementById==='function'?document.getElementById('row-title-input'):null)
}

function isRowTitleEditMounted(){
  if(!rowTitleEditSessionId)return false;
  if(!tasks.some(t=>t.session_id===rowTitleEditSessionId))return false;
  const input=findRowTitleInput();
  return !!(input&&(!input.dataset?.sessionId||input.dataset.sessionId===rowTitleEditSessionId))
}

function startRowTitleEdit(id,previousInput=null){
  const task=tasks.find(x=>x.session_id===id);
  if(!task||task.is_draft_creating||sessionMutationBusy(pendingTitleOverrides,id))return;
  if(typeof cancelTitleEdit==='function')cancelTitleEdit(true);
  closeSwipeRow();
  rowTitleEditRequestId++;
  rowTitleEditSessionId=id;
  const failed=failedSessionTitleDrafts.get(archiveOverrideKey(archiveScope(),id));
  rowTitleEditDraft=failed?.value??(typeof initialCustomTitleDraft==='function'?initialCustomTitleDraft(task):cleanTaskTitle(task));
  rowTitleEditError=failed?.error||'';
  restoredRowTitleInput=previousInput;
  listSignature='';
  renderList(false,true);
  restoredRowTitleInput=null;
  const input=findRowTitleInput();
  input?.focus?.();
  if(!failed)input?.select?.()
}

function cancelRowTitleEdit(rerender=true){
  const hadEdit=!!rowTitleEditSessionId;
  rowTitleEditRequestId++;
  rowTitleEditSessionId=null;
  rowTitleEditDraft='';
  rowTitleEditError='';
  if(!hadEdit||!rerender)return;
  listSignature='';
  renderList()
}

function saveRowCustomTitle(id,nextTitle){
  const input=findRowTitleInput();
  const generation=typeof selectionGeneration==='undefined'?null:selectionGeneration;
  let requestId;
  return persistSessionCustomTitle(id,nextTitle,{
    draft:input?.value??(rowTitleEditSessionId===id?rowTitleEditDraft:nextTitle),
    onStart:()=>{
      cancelRowTitleEdit(false);
      requestId=rowTitleEditRequestId
    },
    onError:()=>{
      if(requestId===rowTitleEditRequestId&&(generation===null||generation===selectionGeneration)&&
        (!input||visibleTasks().some(task=>task.session_id===id)))startRowTitleEdit(id,input)
    },
  })
}

function submitRowTitleEdit(){
  if(!rowTitleEditSessionId)return;
  saveRowCustomTitle(rowTitleEditSessionId,findRowTitleInput()?.value??rowTitleEditDraft)
}

function resetRowTitleEdit(){
  if(rowTitleEditSessionId)saveRowCustomTitle(rowTitleEditSessionId,'')
}

function rowTitleEditorNode(task){
  const row=document.createElement('div');
  row.className='task is-row-editing'+(task.session_id===selected?' selected':'')+(hasUnreadDot(task)?' unread':'')+(task.board_archived?' archived':'')+(task.pinned?' pinned':'');
  row.dataset.sessionId=task.session_id;
  row.setAttribute?.('role','group');
  row.setAttribute?.('aria-label',uiText('sidebar.renameTitle','重命名此会话'));
  const input=restoredRowTitleInput||document.createElement('input');
  if(!restoredRowTitleInput){
    input.type='text';
    input.className='row-title-input';
    input.id='row-title-input';
    input.maxLength=120;
    input.dataset.sessionId=task.session_id;
    input.placeholder=uiText('detail.renamePlaceholder','输入会话名称（留空恢复默认）');
    input.setAttribute?.('aria-label',uiText('detail.renameTitle','重命名会话'));
    input.addEventListener('input',()=>{rowTitleEditDraft=input.value});
    input.addEventListener('keydown',event=>{
      if(event.key==='Enter'){
        if(event.isComposing||event.keyCode===229)return;
        event.preventDefault();
        event.stopPropagation();
        submitRowTitleEdit()
      }else if(event.key==='Escape'){
        event.preventDefault();
        event.stopPropagation();
        cancelRowTitleEdit(true)
      }
    });
  }
  input.value=rowTitleEditDraft;
  const actions=document.createElement('div');
  actions.className='row-title-actions';
  const saveBtn=document.createElement('button');
  saveBtn.type='button';
  saveBtn.id='row-title-save';
  saveBtn.className='row-title-btn primary row-title-save';
  saveBtn.textContent=uiText('common.save','保存');
  saveBtn.addEventListener('click',event=>{
    event.preventDefault();
    event.stopPropagation();
    submitRowTitleEdit()
  });
  const cancelBtn=document.createElement('button');
  cancelBtn.type='button';
  cancelBtn.id='row-title-cancel';
  cancelBtn.className='row-title-btn row-title-cancel';
  cancelBtn.textContent=uiText('common.cancel','取消');
  cancelBtn.addEventListener('click',event=>{
    event.preventDefault();
    event.stopPropagation();
    cancelRowTitleEdit(true)
  });
  actions.append(saveBtn,cancelBtn);
  if(typeof task.custom_title==='string'?task.custom_title.trim():Boolean(task.custom_title)){
    const resetBtn=document.createElement('button');
    resetBtn.type='button';
    resetBtn.id='row-title-reset';
    resetBtn.className='row-title-btn reset row-title-reset';
    resetBtn.textContent=uiText('detail.renameReset','恢复默认');
    resetBtn.addEventListener('click',event=>{
      event.preventDefault();
      event.stopPropagation();
      resetRowTitleEdit()
    });
    actions.append(resetBtn)
  }
  const errEl=document.createElement('span');
  errEl.id='row-title-error';
  errEl.className='row-title-error';
  errEl.setAttribute?.('role','alert');
  errEl.textContent=rowTitleEditError;
  errEl.hidden=!rowTitleEditError;
  row.append(input,actions,errEl);
  return row
}

function setListMode(mode){
  cancelRowTitleEdit(false);
  listMode=['recent','project','group'].includes(mode)?mode:'recent';
  listModeIsAuto=false;
  writeNodeListMode(currentListModeNodeId(),listMode);
  listSignature='';
  renderList()
}

function setGroupQuickFilter(next){
  cancelRowTitleEdit(false);
  const valid=['all','pending','running','unread'].includes(next)?next:'all';
  const target=(groupQuickFilter===valid&&valid!=='all')?'all':valid;
  groupQuickFilter=target;
  statusFilter=(target==='pending'||target==='running')?target:'all';
  showArchived=false;
  if(typeof persistStatusFilter==='function')persistStatusFilter();
  listSignature='';
  renderList()
}

function taskGroupId(task){
  return String(task?.group_id||'').trim()
}

function safeCleanGroupName(rawName,fallbackId=''){
  if(typeof cleanGroupName==='function')return cleanGroupName(rawName,fallbackId);
  const cleaned=String(rawName||'').replace(/\s+/g,' ').trim().replace(/[,，、\s]+$/g,'').trim();
  if(cleaned)return cleaned;
  const fid=String(fallbackId||'').trim();
  return fid||uiText('sidebar.ungrouped','未分组')
}

function safeCleanTopicTitle(task,groupNameOverride=''){
  if(typeof cleanTopicTitle==='function')return cleanTopicTitle(task,groupNameOverride);
  const rawGroup=String(groupNameOverride||task?.group_name||'').replace(/\s+/g,' ').trim();
  const cleanedGroup=rawGroup?safeCleanGroupName(rawGroup,''):'';
  const custom=typeof task?.custom_title==='string'?task.custom_title.trim():'';
  const base=custom||String(task?.topic_title||task?.auto_title||task?.title||'').replace(/\s+/g,' ').trim();
  if(!base)return cleanTaskTitle(task);
  let title=base;
  const candidates=[];
  if(cleanedGroup)candidates.push(cleanedGroup);
  if(rawGroup&&rawGroup!==cleanedGroup)candidates.push(rawGroup);
  for(const g of candidates){
    const esc=g.replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
    const bracketRe=new RegExp('^(?:【|\\[)\\s*'+esc+'[,，、\\s]*\\s*(?:】|\\])\\s*(?:[·•:\\-—：/]+\\s*)?','u');
    if(bracketRe.test(title)){
      const rest=title.replace(bracketRe,'').trim();
      if(rest){title=rest;break}
    }
    const sepRe=new RegExp('^'+esc+'[,，、]*\\s*(?:[·•]|\\s+-\\s+|[-—:：/])\\s*','u');
    if(sepRe.test(title)){
      const rest=title.replace(sepRe,'').trim();
      if(rest){title=rest;break}
    }
  }
  const trimmed=title.replace(/^[,，·•\-—:：\s]+/,'').trim();
  return trimmed||base
}

function taskGroupName(task){
  return safeCleanGroupName(task?.group_name,task?.group_id)
}

function taskSourceKindLabel(kind){
  return ({feishu_group:'飞书群',feishu_dm:'飞书私聊',manual:'手动'})[String(kind||'').trim()]||''
}

function isGroupTaskPending(task){
  if(!task||task.board_archived)return false;
  return Boolean(
    isTaskPending(task)
    ||Number(task.pending_approvals||0)>0
    ||task.needs_approval
    ||Boolean(task.awaiting)
    ||Boolean(task.pending_questions?.length)
    ||Boolean(task.needs_input)
  )
}

function isGroupTaskRunning(task){
  if(!task||task.board_archived||isGroupTaskPending(task))return false;
  return isRunningListTask(task)
}

function taskUnreadFlag(task){
  return typeof hasUnreadDot==='function'?hasUnreadDot(task):Boolean(task?.unread&&!task?.unread_viewed)
}

function groupTaskAttentionState(task){
  if(isGroupTaskPending(task))return 'pending';
  if(isGroupTaskRunning(task))return 'running';
  if(taskUnreadFlag(task))return 'unread';
  return 'done'
}

function setGroupFilter(nextGroupId){
  cancelRowTitleEdit(false);
  selectedGroupId=String(nextGroupId||'').trim();
  try{localStorage.setItem(selectedGroupKey,selectedGroupId)}catch(e){}
  listSignature='';
  renderList()
}

function persistGroupExpandState(){
  try{
    localStorage.setItem(collapsedGroupsKey,JSON.stringify([...collapsedGroups]));
    localStorage.setItem(groupExpandOverridesKey,JSON.stringify(Object.fromEntries(groupExpandOverrides)))
  }catch(e){}
}

function toggleGroup(key,currentlyExpanded){
  cancelRowTitleEdit(false);
  const nextExpanded=typeof currentlyExpanded==='boolean'?!currentlyExpanded:collapsedGroups.has(key);
  groupExpandOverrides.set(key,nextExpanded);
  if(nextExpanded)collapsedGroups.delete(key);
  else collapsedGroups.add(key);
  persistGroupExpandState();
  listSignature='';
  renderList()
}

function jumpToGroup(groupId){
  cancelRowTitleEdit(false);
  listMode='group';
  listModeIsAuto=false;
  selectedGroupId=String(groupId||'').trim();
  groupQuickFilter='all';
  writeNodeListMode(currentListModeNodeId(),'group');
  try{
    localStorage.setItem(selectedGroupKey,selectedGroupId)
  }catch(e){}
  listSignature='';
  renderList()
}

function taskProjectName(task){
  return task.project_name||uiText('sidebar.localTask','本地任务')
}

function taskProjectKey(task){
  return task.project_root||taskProjectName(task)
}

function expandProjectForTask(task){
  if(!task)return;
  const key=taskProjectKey(task),name=taskProjectName(task);
  let changed=false;
  if(key!==name&&collapsedProjects.delete(name)){
    changed=true;
    for(const item of ordinaryListTasks()){
      if(taskProjectName(item)===name&&taskProjectKey(item)!==key)collapsedProjects.add(taskProjectKey(item))
    }
  }
  if(collapsedProjects.delete(key))changed=true;
  if(changed){
    try{
      localStorage.setItem(collapsedProjectsKey,JSON.stringify([...collapsedProjects]))
    }catch(e){}
  }
}

function toggleProject(key,name){
  cancelRowTitleEdit(false);
  if(key!==name&&collapsedProjects.delete(name)){
    for(const task of ordinaryListTasks()){
      if(taskProjectName(task)===name)collapsedProjects.add(taskProjectKey(task))
    }
  }
  collapsedProjects.has(key)?collapsedProjects.delete(key):collapsedProjects.add(key);
  try{
    localStorage.setItem(collapsedProjectsKey,JSON.stringify([...collapsedProjects]))
  }catch(e){}
  listSignature='';
  renderList()
}

const shortDate=new Intl.DateTimeFormat('zh-CN',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false});
const dayOnlyDate=new Intl.DateTimeFormat('zh-CN',{month:'numeric',day:'numeric'});

function listTime(seconds){
  const when=new Date(seconds*1000),now=new Date();
  if(when.toDateString()===now.toDateString())return dateTime.format(when);
  const yest=new Date(now);
  yest.setDate(now.getDate()-1);
  if(when.toDateString()===yest.toDateString())return '昨天';
  return dayOnlyDate.format(when)
}

function closeSwipeRow(wrap=activeSwipeWrap){
  if(!wrap)return;
  wrap.classList?.remove?.('swiped','swiping');
  const row=wrap.querySelector?.('a.task');
  if(row){
    row.classList?.remove?.('swiped');
    if(row.style)row.style.transform=''
  }
  const tray=wrap.querySelector?.('.task-swipe-tray');
  tray?.setAttribute?.('aria-hidden','true');
  if(activeSwipeWrap===wrap)activeSwipeWrap=null
}

function openSwipeRow(wrap,row,tray){
  if(activeSwipeWrap&&activeSwipeWrap!==wrap)closeSwipeRow(activeSwipeWrap);
  wrap.classList?.add?.('swiped');
  row.classList?.add?.('swiped');
  if(row.style)row.style.transform='';
  tray?.setAttribute?.('aria-hidden','false');
  activeSwipeWrap=wrap
}

function attachRowSwipe(wrap,row,tray){
  if(!row||typeof row.addEventListener!=='function')return;
  let sx=0,sy=0,lx=0,ly=0,axis='',tracking=false;
  const trayWidth=Number(wrap.dataset.trayCount||1)*68;
  row.addEventListener('touchstart',event=>{
    const t=event.touches?.[0];
    if(!t||(event.touches?.length||0)>1){tracking=false;return}
    if(activeSwipeWrap&&activeSwipeWrap!==wrap)closeSwipeRow(activeSwipeWrap);
    tracking=true;
    sx=lx=t.clientX;
    sy=ly=t.clientY;
    axis=''
  },{passive:true});
  row.addEventListener('touchmove',event=>{
    if(!tracking)return;
    const t=event.touches?.[0]||event.changedTouches?.[0];
    if(!t)return;
    const dx=t.clientX-sx,dy=t.clientY-sy;
    lx=t.clientX;
    ly=t.clientY;
    if(!axis){
      if(Math.abs(dy)>Math.abs(dx)&&Math.abs(dy)>8){
        axis='y';tracking=false;wrap.classList?.remove?.('swiping');if(row.style)row.style.transform='';return
      }
      if(Math.abs(dx)>Math.abs(dy)&&Math.abs(dx)>8)axis='x'
    }
    if(axis==='x'){
      if(dx<0){
        event.preventDefault?.();
        wrap.classList?.add?.('swiping');
        const offset=Math.max(-trayWidth,Math.min(0,dx));
        if(row.style)row.style.transform='translateX('+offset+'px)'
      }else if(wrap.classList?.contains?.('swiped')){
        event.preventDefault?.();
        const offset=Math.max(-trayWidth,Math.min(0,-trayWidth+dx));
        if(row.style)row.style.transform='translateX('+offset+'px)'
      }
    }
  },{passive:false});
  const end=event=>{
    if(!tracking)return;
    tracking=false;
    const t=event.changedTouches?.[0];
    const dx=(t?t.clientX:lx)-sx,dy=(t?t.clientY:ly)-sy;
    wrap.classList?.remove?.('swiping');
    if(row.style)row.style.transform='';
    if(axis==='y'||Math.abs(dy)>Math.abs(dx))return;
    if(dx<-40&&(Math.abs(dy)<20||(Math.abs(dx)>65&&Math.abs(dy)<Math.abs(dx)*0.4))){
      row.dataset.swipeSuppressUntil=String(Date.now()+350);
      openSwipeRow(wrap,row,tray)
    }else if(wrap.classList?.contains?.('swiped')&&dx>20){
      row.dataset.swipeSuppressUntil=String(Date.now()+350);
      closeSwipeRow(wrap)
    }else if(axis==='x'){
      closeSwipeRow(wrap)
    }
  };
  row.addEventListener('touchend',end,{passive:true});
  row.addEventListener('touchcancel',()=>{tracking=false;wrap.classList?.remove?.('swiping');if(row.style)row.style.transform=''},{passive:true})
}

function isTaskPending(task){
  const needsRuling=typeof teamGateNeedsRuling==='function'?teamGateNeedsRuling(task):!!(task?.team?.enabled&&task.team.status!=='running'&&task.team.final_gate_state?.status==='fuse_warning');
  return !!(needsRuling||task?.needs_approval||Number(task?.pending_approvals)>0||task?.awaiting==='question'||Boolean(task?.pending_questions?.length)||(task?.status==='running'&&task?.needs_input))
}

function matchesTaskSearch(task,query){
  const q=String(query||'').trim().toLowerCase();
  if(!q)return true;
  const hay=[task?.custom_title,task?.auto_title,task?.title,task?.topic_title,task?.topic_key,task?.group_name,task?.group_id,task?.summary_one_liner,task?.project_name,task?.cwd,task?.project_root,task?.session_id,task?.native_session_id].filter(Boolean).join('\n').toLowerCase();
  return q.split(/\s+/).every(term=>hay.includes(term))
}

const contentSearchHits=new Map();
let contentSearchKey='',contentSearchSeq=0,contentSearchTimer=0,contentSearchAbort=null,contentSearchLoading=false;

function resetContentSearch(){
  contentSearchSeq++;
  clearTimeout(contentSearchTimer);
  contentSearchTimer=0;
  contentSearchAbort?.abort();
  contentSearchAbort=null;
  contentSearchHits.clear();
  contentSearchKey='';
  contentSearchLoading=false
}

// Clear results before the computer switch handler restores the next computer's list and query.
if(typeof Tatai!=='undefined')Tatai.computers?.subscribeSwitch?.(resetContentSearch);

function taskContentSearchKey(){
  const query=taskSearchQuery.trim();
  if(!query||(typeof isShareGuest==='function'&&isShareGuest()))return '';
  const computer=typeof currentComputerEpoch==='function'
    ?currentComputerEpoch()
    :(typeof Tatai!=='undefined'?Tatai.computers?.activeId?.():'');
  return JSON.stringify([computer,query,statusFilter==='archived'||showArchived])
}

function syncContentSearch(){
  const key=taskContentSearchKey();
  if(key===contentSearchKey)return;
  resetContentSearch();
  if(!key)return;
  contentSearchKey=key;
  contentSearchLoading=true;
  const query=taskSearchQuery.trim();
  const includeArchived=statusFilter==='archived'||showArchived;
  const seq=contentSearchSeq;
  const isCurrent=()=>seq===contentSearchSeq&&key===taskContentSearchKey();
  contentSearchTimer=setTimeout(async()=>{
    if(!isCurrent())return;
    contentSearchTimer=0;
    const controller=contentSearchAbort=typeof AbortController==='function'?new AbortController():{signal:undefined,abort(){}};
    try{
      const data=await fetchBoardJson('/api/sessions/search?q='+encodeURIComponent(query)+'&limit=50&include_archived='+Number(includeArchived),{signal:controller.signal});
      if(!isCurrent()||!Array.isArray(data?.matches))return;
      for(const hit of data.matches){
        if(typeof hit?.session_id==='string')contentSearchHits.set(hit.session_id,hit)
      }
    }catch(e){
      // The metadata filter remains available if this computer cannot search messages.
    }finally{
      if(isCurrent()){
        contentSearchAbort=null;
        contentSearchLoading=false;
        renderList()
      }
    }
  },220)
}

function matchesTaskListSearch(task){
  return matchesTaskSearch(task,taskSearchQuery)||contentSearchHits.has(task.session_id)
}

function setTaskSearch(query){
  const next=String(query||'');
  if(next===taskSearchQuery)return;
  cancelRowTitleEdit(false);
  taskSearchQuery=next;
  const hasQuery=!!taskSearchQuery.trim();
  const clearBtn=typeof $==='function'?$('task-search-clear'):null;
  if(clearBtn)clearBtn.hidden=!hasQuery;
  const toggleBtn=typeof $==='function'?$('task-search-toggle'):null;
  if(toggleBtn)toggleBtn.classList?.toggle?.('has-query',hasQuery);
  if(hasQuery){
    const wrap=typeof $==='function'?$('sidebar-search'):null;
    if(wrap)wrap.hidden=false;
    if(toggleBtn){toggleBtn.setAttribute('aria-expanded','true');toggleBtn.classList?.add?.('is-open')}
  }
  listSignature='';
  renderList()
}

function setStatusFilter(next){
  cancelRowTitleEdit(false);
  const chosen=normalizeStatusFilter(next);
  const enteringArchived=chosen==='archived'&&statusFilter!=='archived';
  statusFilter=chosen;
  showArchived=chosen==='archived';
  groupQuickFilter=(chosen==='pending'||chosen==='running')?chosen:'all';
  persistStatusFilter();
  if(enteringArchived&&typeof requestArchivedSessionsLoad==='function'){
    requestArchivedSessionsLoad()
  }
  listSignature='';
  renderList()
}

function setHostFilter(next){
  cancelRowTitleEdit(false);
  hostFilter=next||'all';
  listSignature='';
  renderList()
}

function renderTaskRowTime(row,task){
  const time=row.querySelector('.task-time');
  const pt=promptTime(task);
  if(time&&pt){
    time.textContent=listTime(pt);
    time.title=shortDate.format(new Date(pt*1000))
  }
}

function listRow(task,{inRecentFinished=false}={}){
  const wrap=document.createElement('div');
  wrap.className='task-swipe';
  wrap.dataset.sessionId=task.session_id;
  if(task.is_draft_creating){
    wrap.dataset.trayCount='0';
    wrap.append(taskRow(task));
    return wrap
  }
  if(task.is_repo_integrator===true){
    wrap.dataset.trayCount='0';
    const row=taskRow(task,contentSearchHits.get(task.session_id),taskSearchQuery);
    renderTaskRowTime(row,task);
    wrap.append(row);
    return wrap
  }
  if(rowTitleEditSessionId&&rowTitleEditSessionId===task.session_id){
    wrap.dataset.trayCount='0';
    wrap.append(rowTitleEditorNode(task));
    return wrap
  }
  const tray=document.createElement('div');
  tray.className='task-swipe-tray';
  tray.setAttribute?.('aria-hidden','true');
  const canMarkRead=task.unread||inRecentFinished;
  const readTitle=canMarkRead?(inRecentFinished
    ?uiText('sidebar.markRecentFinishedReadTitle','标为已读并从「刚完成」移除')
    :uiText('sidebar.markReadTitle','标为已读')):'';
  const onRead=event=>{
    event.preventDefault();
    event.stopPropagation();
    closeSwipeRow(wrap);
    if(inRecentFinished||runningRecentFinished.has(task.session_id))dismissRunningRecentFinished(task.session_id);
    else markRead(task.session_id)
  };
  let trayCount=0;
  if(canMarkRead){
    const sRead=document.createElement('button');
    sRead.type='button';
    sRead.className='swipe-act swipe-read';
    sRead.textContent='已读';
    sRead.title=readTitle;
    sRead.addEventListener('click',onRead);
    tray.append(sRead);
    trayCount++
  }
  const sRename=document.createElement('button');
  sRename.type='button';
  sRename.className='swipe-act swipe-rename';
  sRename.textContent=uiText('sidebar.rename','改名');
  sRename.addEventListener('click',event=>{
    event.preventDefault();
    event.stopPropagation();
    closeSwipeRow(wrap);
    startRowTitleEdit(task.session_id)
  });
  tray.append(sRename);
  trayCount++;
  const sArch=document.createElement('button');
  sArch.type='button';
  sArch.className='swipe-act swipe-archive';
  sArch.textContent=task.board_archived?'恢复':'归档';
  sArch.addEventListener('click',event=>{
    event.preventDefault();
    event.stopPropagation();
    closeSwipeRow(wrap);
    setArchived(task.session_id,!task.board_archived,sArch)
  });
  tray.append(sArch);
  trayCount++;
  wrap.dataset.trayCount=String(trayCount);

  const row=taskRow(task,contentSearchHits.get(task.session_id),taskSearchQuery);
  if(task.pinned){
    row.classList.add('pinned');
    const pinMark=document.createElement('span');
    pinMark.className='pin-indicator';
    pinMark.title=uiText('sidebar.pinnedTag','已置顶');
    pinMark.setAttribute?.('aria-label',uiText('sidebar.pinnedTag','已置顶'));
    pinMark.innerHTML=PIN_ICON_SVG;
    const top=row.querySelector('.task-top');
    if(top&&typeof top.prepend==='function')top.prepend(pinMark)
  }
  const bottom=row.querySelector('.task-bottom');
  let worktreeRow=null;
  if(bottom&&typeof worktreeRowBadges==='function'){
    const badges=worktreeRowBadges(task);
    const waiting=task.worktree_wait?.status==='waiting';
    const status=waiting?bottom.querySelector('.state-tag'):null;
    if(status)status.hidden=true;
    if(badges.length){
      worktreeRow=document.createElement('div');
      worktreeRow.className='task-worktree-row';
      const badgeGroup=document.createElement('div');
      badgeGroup.className='task-worktree-badges';
      badgeGroup.append(...badges);
      worktreeRow.append(badgeGroup);
      row.insertBefore(worktreeRow,row.querySelector('.task-search-snippet')||null)
    }
  }
  if(task.board_archived&&bottom){
    row.classList.add('archived');
    const tag=document.createElement('span');
    tag.className='archived-tag';
    tag.textContent=uiText('sidebar.archivedTag','已归档');
    bottom.append(tag)
  }
  if(bottom){
    const actions=document.createElement('span');
    actions.className='row-actions';
    if(canMarkRead){
      const read=document.createElement('button');
      read.type='button';
      read.className='mark-read';
      read.textContent='已读';
      read.title=readTitle;
      read.addEventListener('click',onRead);
      actions.append(read)
    }
    const pinSupported=typeof Tatai==='undefined'||!Tatai.capabilities||Tatai.capabilities.get().pin!==false;
    if(pinSupported){
      const pin=document.createElement('button');
      pin.type='button';
      pin.disabled=sessionMutationBusy(pendingPinOverrides,task.session_id);
      pin.className='row-pin'+(task.pinned?' is-pinned':'')+(pin.disabled?' is-action-busy':'');
      pin.setAttribute?.('aria-busy',String(pin.disabled));
      pin.setAttribute?.('aria-pressed',String(!!task.pinned));
      pin.title=task.pinned?uiText('sidebar.unpinTitle','取消置顶此会话'):uiText('sidebar.pinTitle','置顶此会话到列表顶部');
      pin.setAttribute?.('aria-label',task.pinned?uiText('sidebar.unpin','取消置顶'):uiText('sidebar.pin','置顶'));
      pin.innerHTML=PIN_ICON_SVG;
      pin.addEventListener('click',event=>{
        event.preventDefault();
        event.stopPropagation();
        setPinned(task.session_id,!task.pinned)
      });
      actions.append(pin)
    }
    const rename=document.createElement('button');
    rename.type='button';
    rename.disabled=sessionMutationBusy(pendingTitleOverrides,task.session_id);
    rename.className='row-rename'+(rename.disabled?' is-action-busy':'');
    rename.textContent=uiText('sidebar.rename','改名');
    rename.title=uiText('sidebar.renameTitle','重命名此会话');
    rename.addEventListener('click',event=>{
      event.preventDefault();
      event.stopPropagation();
      startRowTitleEdit(task.session_id)
    });
    actions.append(rename);
    const archive=document.createElement('button');
    archive.type='button';
    archive.className='row-archive'+(task.board_archived?' row-restore':'');
    archive.textContent=task.board_archived?'恢复':'归档';
    archive.title=task.board_archived?uiText('sidebar.unarchiveTitle','放回会话列表'):uiText('sidebar.archiveTitle','只在看板里隐藏，不影响原会话；之后完成新一轮时会自动回到列表');
    archive.addEventListener('click',event=>{
      event.preventDefault();
      event.stopPropagation();
      setArchived(task.session_id,!task.board_archived,archive)
    });
    actions.append(archive);
    (worktreeRow||bottom).append(actions)
  }
  renderTaskRowTime(row,task);
  attachRowSwipe(wrap,row,tray);
  wrap.append(tray,row);
  return wrap
}

const RECENT_FINISHED_ICON_SVG='<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="6"/><path d="M5.5 8.2 7.2 9.9 10.7 6.3"/></svg>';
const runningTrackersByComputer=new Map();
function runningTrackerKey(compId){
  return (typeof computerCacheScope==='function'?computerCacheScope(compId):(!compId||compId==='local'?'':'pc:'+compId+':'))||'local';
}
function getRunningTracker(compId){
  const key=runningTrackerKey(compId);
  if(!runningTrackersByComputer.has(key))runningTrackersByComputer.set(key,{seen:new Set(),recent:new Map()});
  return runningTrackersByComputer.get(key);
}
let seenRunningInView=getRunningTracker('local').seen;
let runningRecentFinished=getRunningTracker('local').recent;
function activateRunningTracker(compId){
  const tracker=getRunningTracker(compId);
  seenRunningInView=tracker.seen;
  runningRecentFinished=tracker.recent;
  return tracker;
}
function activeRunningTracker(){
  return activateRunningTracker(typeof currentActiveComputerId==='function'?currentActiveComputerId():'local');
}

function isActivelyRunningTask(task){
  return !task.board_archived&&(task.status==='running'||task.status==='launching'||!!task.is_draft_creating)&&!isTaskPending(task)
}

function hasActiveAsyncWatch(task){
  return Array.isArray(task?.async_watches)&&task.async_watches.some(watch=>watch&&watch.status==='active')
}

function isNonTerminalAutoProgress(task){
  if(!task||isTaskPending(task))return false;
  const progressing=hasActiveAsyncWatch(task)
    ||task.handoff_report_pending===true||task.worktree_deploy_running===true
    ||(typeof taskDeployCallbackBadge==='function'&&taskDeployCallbackBadge(task)?.tone==='watching')
    ||task.worktree_conflict_running===true;
  return progressing&&!(typeof taskRowError==='function'?taskRowError(task):task.last_error)
}

function syncRunningRecentFinished(){
  const activeId=typeof currentActiveComputerId==='function'?currentActiveComputerId():'local';
  activateRunningTracker(activeId);
  const listTasks=ordinaryListTasks();
  if(typeof tasksOwnerComputerId!=='undefined'&&tasksOwnerComputerId&&activeId&&tasksOwnerComputerId!==activeId)return;
  if(typeof initialTasksLoaded==='boolean'&&!initialTasksLoaded&&!listTasks.length)return;
  syncRunningRecentFinishedFor(activeId,listTasks);
}

function syncRunningRecentFinishedFor(compId,rawTasks){
  const {seen,recent}=getRunningTracker(compId);
  const listTasks=(rawTasks||[]).filter(task=>task&&task.is_repo_integrator!==true&&!task.is_draft_creating);
  const byId=new Map();
  const now=Date.now();
  for(const task of listTasks){
    const sid=task.session_id;
    if(!sid)continue;
    byId.set(sid,task);
    if(task._unreadPrefetchHeld||(typeof isUnreadPrefetchHeld==='function'&&isUnreadPrefetchHeld(sid,compId))){
      recent.delete(sid);
    }else if(isActivelyRunningTask(task)){
      seen.add(sid);
      recent.delete(sid);
    }else if(!task.board_archived&&(hasActiveAsyncWatch(task)||isNonTerminalAutoProgress(task))){
      seen.delete(sid);
      recent.delete(sid);
    }else if(seen.has(sid)){
      seen.delete(sid);
      if(!task.board_archived)recent.set(sid,now);
    }
  }
  for(const sid of [...seen]){
    if(!byId.has(sid))seen.delete(sid);
  }
  for(const sid of recent.keys()){
    const task=byId.get(sid);
    if(!task||task.board_archived||hasActiveAsyncWatch(task)||isNonTerminalAutoProgress(task))recent.delete(sid);
  }
}

function dismissRunningRecentFinished(sid){
  activeRunningTracker();
  runningRecentFinished.delete(sid);
  if(tasks.find(task=>task.session_id===sid)?.unread)markRead(sid);
  listSignature='';
  renderListPreservingTitleInput()
}

function clearRunningRecentFinished(button){
  if(readAllPendingScopes.has(archiveScope()))return;
  const unread=visibleRunningRecentFinished().filter(task=>task.unread);
  activeRunningTracker().recent.clear();
  listSignature='';
  if(unread.length)return markAllVisibleRead(unread,button);
  renderList();
}

function visibleRunningRecentFinished(){
  if(statusFilter!=='running')return [];
  activeRunningTracker();
  const pool=filteredTaskPool().filter(task=>!isActivelyRunningTask(task)
    &&(task.unread||(runningRecentFinished.has(task.session_id)
      &&!hasActiveAsyncWatch(task)&&!isNonTerminalAutoProgress(task))));
  const finishedAt=task=>Math.max(runningRecentFinished.get(task.session_id)||0,activityTime(task)*1000);
  return pool.sort((a,b)=>finishedAt(b)-finishedAt(a)||promptTime(b)-promptTime(a)||a.session_id.localeCompare(b.session_id));
}

function recentFinishedSection(items){
  const section=document.createElement('section');
  section.className='recent-finished-group';
  section.setAttribute('aria-label',uiText('sidebar.recentFinishedGroup','刚完成'));
  const head=document.createElement('div');
  head.className='recent-finished-head';
  const left=document.createElement('div');
  left.className='recent-finished-head-left';
  const icon=document.createElement('span');
  icon.className='recent-finished-icon';
  icon.setAttribute('aria-hidden','true');
  icon.innerHTML=RECENT_FINISHED_ICON_SVG;
  const label=document.createElement('span');
  label.textContent=uiText('sidebar.recentFinishedGroup','刚完成');
  const count=document.createElement('span');
  count.className='pinned-group-count';
  count.textContent=String(items.length);
  left.append(icon,label,count);
  const clearBtn=document.createElement('button');
  clearBtn.type='button';
  clearBtn.className='recent-finished-clear';
  setReadAllButtonBusy(clearBtn,readAllPendingScopes.has(archiveScope()));
  clearBtn.title=uiText('sidebar.clearRecentFinishedTitle','将「刚完成」中的会话全部标为已读并清空');
  clearBtn.addEventListener('click',()=>clearRunningRecentFinished(clearBtn));
  head.append(left,clearBtn);
  section.append(head);
  for(const task of items)section.append(listRow(task,{inRecentFinished:true}));
  return section;
}

function pinnedSection(pinnedItems){
  const section=document.createElement('section');
  section.className='pinned-group';
  section.setAttribute('aria-label',uiText('sidebar.pinnedGroup','已置顶'));
  const head=document.createElement('div');
  head.className='pinned-group-head';
  const icon=document.createElement('span');
  icon.className='pinned-group-icon';
  icon.setAttribute('aria-hidden','true');
  icon.innerHTML=PIN_ICON_SVG;
  const label=document.createElement('span');
  label.textContent=uiText('sidebar.pinnedGroup','已置顶');
  const count=document.createElement('span');
  count.className='pinned-group-count';
  count.textContent=String(pinnedItems.length);
  head.append(icon,label,count);
  section.append(head);
  for(const task of pinnedItems)section.append(listRow(task));
  return section
}

function sortPinnedTasks(items){
  return [...items].sort((a,b)=>Number(b.pinned_at||0)-Number(a.pinned_at||0)||promptTime(b)-promptTime(a)||a.session_id.localeCompare(b.session_id))
}

function listRows(){
  const recentFinished=visibleRunningRecentFinished();
  const recentIds=new Set(recentFinished.map(task=>task.session_id));
  const shown=visibleTasks().filter(task=>!recentIds.has(task.session_id));
  for(const button of document.querySelectorAll('.list-mode button'))button.setAttribute('aria-pressed',String(button.dataset.mode===listMode));
  const labelEl=typeof $==='function'?$('list-label'):null;
  if(labelEl){
    labelEl.textContent=statusFilter==='archived'
      ?uiText('sidebar.archivedView','已归档会话')
      :{recent:uiText('sidebar.recentTasks','最近任务'),project:uiText('sidebar.byProject','按项目'),group:uiText('sidebar.byGroup','按群聊')}[listMode]
  }
  const readingRecent=statusFilter==='running'&&readAllPendingScopes.has(archiveScope());
  const rows=recentFinished.length||readingRecent?[recentFinishedSection(recentFinished)]:[];
  if(!contentSearchHits.size)return rows.concat(groupedListRows(shown));
  const messageOnly=task=>contentSearchHits.has(task.session_id)&&!matchesTaskSearch(task,taskSearchQuery);
  return rows.concat(groupedListRows(shown.filter(task=>!messageOnly(task))),groupedListRows(shown.filter(messageOnly)));
}

function createPinGlyph(){
  if(typeof document.createElementNS==='function'){
    const ns='http://www.w3.org/2000/svg';
    const svg=document.createElementNS(ns,'svg');
    svg.setAttribute('viewBox','0 0 16 16');
    svg.setAttribute('aria-hidden','true');
    const path=document.createElementNS(ns,'path');
    path.setAttribute('d','M9.8 2.2 13.8 6.2 12.6 7.4 11.4 6.7 8.8 9.3 9.4 11.3 8.3 12.4 5.9 10 3 12.9 2.1 12 5 9.1 2.6 6.7 3.7 5.6 5.7 6.2 8.3 3.6 7.6 2.4z');
    path.setAttribute('fill','currentColor');
    svg.append(path);
    return svg
  }
  const fallback=document.createElement('span');
  fallback.setAttribute('aria-hidden','true');
  fallback.textContent='置顶';
  return fallback
}

function isMemberListGroupName(name){
  const s=String(name||'').trim();
  if(!s)return false;
  if(/等\s*\d+\s*人/u.test(s))return true;
  const parts=s.split(/[,，、]+/).map(p=>p.trim()).filter(Boolean);
  return parts.length>=2&&parts.every(p=>p.length<=16)
}

function chatAvatarVariant(name,sourceKind){
  if(sourceKind==='feishu_dm')return 'dm';
  if(isMemberListGroupName(name))return 'small';
  return 'group'
}

function createChatAvatarIcon(variant){
  const ns='http://www.w3.org/2000/svg';
  if(typeof document.createElementNS!=='function'){
    const fallback=document.createElement('span');
    fallback.className='chat-avatar-icon';
    fallback.textContent=variant==='dm'?'私':'群';
    return fallback
  }
  const svg=document.createElementNS(ns,'svg');
  svg.setAttribute('class','chat-avatar-icon');
  svg.setAttribute('viewBox','0 0 20 20');
  svg.setAttribute('fill','none');
  svg.setAttribute('stroke','currentColor');
  svg.setAttribute('stroke-width','1.65');
  svg.setAttribute('stroke-linecap','round');
  svg.setAttribute('stroke-linejoin','round');
  svg.setAttribute('aria-hidden','true');
  const add=(tag,attrs)=>{
    const el=document.createElementNS(ns,tag);
    for(const [k,v] of Object.entries(attrs))el.setAttribute(k,String(v));
    svg.append(el)
  };
  if(variant==='dm'){
    add('path',{d:'M4 5.5A2.5 2.5 0 0 1 6.5 3h7A2.5 2.5 0 0 1 16 5.5v5a2.5 2.5 0 0 1-2.5 2.5H9l-3.1 2.3a.5.5 0 0 1-.9-.4V13h-.5A2.5 2.5 0 0 1 4 10.5v-5z'});
    add('path',{d:'M7.5 7.4h5'});
    add('path',{d:'M7.5 10h3.2'})
  }else if(variant==='small'){
    add('circle',{cx:'10',cy:'6.6',r:'2.15'});
    add('path',{d:'M6.2 15.2a3.8 3.8 0 0 1 7.6 0'});
    add('circle',{cx:'4.6',cy:'8.2',r:'1.5'});
    add('path',{d:'M2.3 14.8a2.5 2.5 0 0 1 2.6-2.3'});
    add('circle',{cx:'15.4',cy:'8.2',r:'1.5'});
    add('path',{d:'M17.7 14.8a2.5 2.5 0 0 0-2.6-2.3'})
  }else{
    add('circle',{cx:'7.6',cy:'7',r:'2.4'});
    add('path',{d:'M3.1 15.4a4.5 4.5 0 0 1 9 0'});
    add('circle',{cx:'13.6',cy:'7.5',r:'1.9'});
    add('path',{d:'M13.2 15.4h3.7a3.3 3.3 0 0 0-3.1-3.3'})
  }
  return svg
}

function createChatAvatar(name,sourceKind,state){
  const variant=chatAvatarVariant(name,sourceKind);
  const wrap=document.createElement('span');
  wrap.className='chat-avatar chat-avatar-'+variant+(state==='pending'?' is-pending':'');
  wrap.dataset.avatarVariant=variant;
  wrap.setAttribute('aria-hidden','true');
  wrap.append(createChatAvatarIcon(variant));
  if(state==='pending'||state==='running'||state==='unread'){
    const dot=document.createElement('span');
    dot.className='chat-avatar-dot is-'+state;
    wrap.append(dot)
  }
  return wrap
}

function isRedundantSummaryForTitle(summary,pureTitle){
  if(!summary||!pureTitle)return true;
  if(summary===pureTitle)return true;
  const cleanedSummary=typeof fallbackTopicTitleFromSummary==='function'?fallbackTopicTitleFromSummary(summary):summary;
  if(cleanedSummary&&cleanedSummary===pureTitle)return true;
  if(summary.includes(pureTitle)&&summary.length-pureTitle.length<=36)return true;
  return false
}

function buildGroupRowActionsAndTray(wrap,task,{inRecentFinished=false}={}){
  const tray=document.createElement('div');
  tray.className='task-swipe-tray';
  tray.setAttribute('aria-hidden','true');
  const canMarkRead=Boolean(task.unread||inRecentFinished);
  const readTitle=inRecentFinished
    ?uiText('sidebar.markRecentFinishedReadTitle','标为已读并从「刚完成」移除')
    :uiText('sidebar.markReadTitle','标为已读');
  const onRead=event=>{
    event.preventDefault();
    event.stopPropagation();
    closeSwipeRow(wrap);
    if(inRecentFinished||runningRecentFinished.has(task.session_id))dismissRunningRecentFinished(task.session_id);
    else if(typeof markRead==='function')markRead(task.session_id)
  };
  let trayCount=0;
  if(canMarkRead){
    const sRead=document.createElement('button');
    sRead.type='button';
    sRead.className='swipe-act swipe-read';
    sRead.textContent='已读';
    sRead.title=readTitle;
    sRead.addEventListener('click',onRead);
    tray.append(sRead);
    trayCount++
  }
  const sRename=document.createElement('button');
  sRename.type='button';
  sRename.className='swipe-act swipe-rename';
  sRename.textContent=uiText('sidebar.rename','改名');
  sRename.addEventListener('click',event=>{
    event.preventDefault();
    event.stopPropagation();
    closeSwipeRow(wrap);
    startRowTitleEdit(task.session_id)
  });
  tray.append(sRename);
  trayCount++;
  const sArch=document.createElement('button');
  sArch.type='button';
  sArch.className='swipe-act swipe-archive';
  sArch.textContent=task.board_archived?'恢复':'归档';
  sArch.addEventListener('click',event=>{
    event.preventDefault();
    event.stopPropagation();
    closeSwipeRow(wrap);
    if(typeof setArchived==='function')setArchived(task.session_id,!task.board_archived,sArch)
  });
  tray.append(sArch);
  trayCount++;
  wrap.dataset.trayCount=String(trayCount);

  const actions=document.createElement('span');
  actions.className='row-actions chat-row-actions';
  if(canMarkRead){
    const read=document.createElement('button');
    read.type='button';
    read.className='mark-read';
    read.textContent='已读';
    read.title=readTitle;
    read.addEventListener('click',onRead);
    actions.append(read)
  }
  const pinSupported=typeof Tatai==='undefined'||!Tatai.capabilities||Tatai.capabilities.get().pin!==false;
  if(pinSupported){
    const pin=document.createElement('button');
    pin.type='button';
    pin.disabled=sessionMutationBusy(pendingPinOverrides,task.session_id);
    pin.className='row-pin'+(task.pinned?' is-pinned':'')+(pin.disabled?' is-action-busy':'');
    pin.setAttribute('aria-busy',String(pin.disabled));
    pin.setAttribute('aria-pressed',String(!!task.pinned));
    pin.title=task.pinned?uiText('sidebar.unpinTitle','取消置顶此会话'):uiText('sidebar.pinTitle','置顶此会话到列表顶部');
    pin.setAttribute('aria-label',task.pinned?uiText('sidebar.unpin','取消置顶'):uiText('sidebar.pin','置顶'));
    pin.append(createPinGlyph());
    pin.addEventListener('click',event=>{
      event.preventDefault();
      event.stopPropagation();
      if(typeof setPinned==='function')setPinned(task.session_id,!task.pinned)
    });
    actions.append(pin)
  }
  const rename=document.createElement('button');
  rename.type='button';
  rename.disabled=sessionMutationBusy(pendingTitleOverrides,task.session_id);
  rename.className='row-rename'+(rename.disabled?' is-action-busy':'');
  rename.textContent=uiText('sidebar.rename','改名');
  rename.title=uiText('sidebar.renameTitle','重命名此会话');
  rename.addEventListener('click',event=>{
    event.preventDefault();
    event.stopPropagation();
    startRowTitleEdit(task.session_id)
  });
  actions.append(rename);
  const archive=document.createElement('button');
  archive.type='button';
  archive.className='row-archive'+(task.board_archived?' row-restore':'');
  archive.textContent=task.board_archived?'恢复':'归档';
  archive.title=task.board_archived?uiText('sidebar.unarchiveTitle','放回会话列表'):uiText('sidebar.archiveTitle','只在看板里隐藏，不影响原会话；之后完成新一轮时会自动回到列表');
  archive.addEventListener('click',event=>{
    event.preventDefault();
    event.stopPropagation();
    if(typeof setArchived==='function')setArchived(task.session_id,!task.board_archived,archive)
  });
  actions.append(archive);
  return {tray,actions}
}

function attachChatTaskRowNavigation(a,task){
  const creating=!!task.is_draft_creating;
  if(creating){
    a.addEventListener('click',event=>{
      event.preventDefault();
      if(typeof navigateToPendingDraft==='function')navigateToPendingDraft(task.draft_id)
    });
    return
  }
  if(typeof prefetchSessionIntent==='function'){
    a.addEventListener('pointerdown',event=>{
      if(event.button===0&&event.isPrimary!==false&&!(event.metaKey||event.ctrlKey||event.shiftKey||event.altKey))prefetchSessionIntent(task.session_id)
    });
    a.addEventListener('mouseenter',event=>{
      if(event.pointerType!=='touch'&&!event.sourceCapabilities?.firesTouchEvents&&matchMedia('(any-hover:hover)').matches)prefetchSessionIntent(task.session_id)
    });
  }
  a.addEventListener('click',event=>{
    if(event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;
    if(Number(a.dataset.swipeSuppressUntil||0)>Date.now()){event.preventDefault();return}
    const wrap=a.parentNode;
    if(wrap?.classList?.contains?.('swiped')){
      event.preventDefault();
      closeSwipeRow(wrap);
      return
    }
    event.preventDefault();
    if(typeof navigateToTask==='function')navigateToTask(task.session_id,true);
    else if(typeof select==='function')select(task.session_id,true)
  })
}

function formatGroupRowTime(task){
  const ts=typeof activityTime==='function'?activityTime(task):Number(task?.last_activity_at||task?.updated_at||task?.created_at||0);
  return ts>0?listTime(ts):''
}

function singleGroupChatCard(group){
  const task=group.items[0];
  if(rowTitleEditSessionId===task.session_id&&!task.is_draft_creating)return rowTitleEditorNode(task);
  const creating=!!task.is_draft_creating;
  const active=creating?typeof draft!=='undefined'&&draft?.id===task.draft_id:task.session_id===selected;
  const state=groupTaskAttentionState(task);
  const wrap=document.createElement('div');
  wrap.className='task-swipe chat-single-wrap'+(active?' has-selected':'');
  wrap.dataset.sessionId=task.session_id;
  wrap.dataset.groupId=group.gid;

  const {tray,actions}=buildGroupRowActionsAndTray(wrap,task);

  const a=document.createElement('a');
  a.className='task chat-card chat-single-card has-group-meta'
    +(active?' selected':'')
    +(taskUnreadFlag(task)?' unread':'')
    +(task.board_archived?' archived':'')
    +(task.pinned?' pinned':'')
    +(state==='pending'?' is-pending':state==='running'?' is-running':'');
  a.href=creating
    ?(typeof boardListUrl==='function'?boardListUrl():boardPath('/'))
    :(typeof boardTaskUrl==='function'?boardTaskUrl(task.session_id):boardPath('/?task='+encodeURIComponent(task.session_id)));
  a.dataset.sessionId=task.session_id;
  a.dataset.groupId=group.gid;
  a.setAttribute('aria-current',active?'true':'false');

  const avatar=createChatAvatar(group.name,task.source_kind||group.sourceKind,state);
  const body=document.createElement('div');
  body.className='chat-card-body';

  const line1=document.createElement('div');
  line1.className='chat-card-line1';
  const nameEl=document.createElement('span');
  nameEl.className='chat-group-name';
  nameEl.textContent=group.name;
  nameEl.title=group.name;
  line1.append(nameEl);
  if((task.source_kind||group.sourceKind)==='feishu_dm'){
    const dmTag=document.createElement('span');
    dmTag.className='chat-kind-tag';
    dmTag.textContent='私聊';
    line1.append(dmTag)
  }
  const right=document.createElement('span');
  right.className='chat-card-right';
  const timeEl=document.createElement('span');
  timeEl.className='task-time chat-time';
  timeEl.textContent=formatGroupRowTime(task);
  right.append(timeEl);
  line1.append(right);

  const line2=document.createElement('div');
  line2.className='chat-card-line2';
  const pureTitle=safeCleanTopicTitle(task,group.name);
  const topicEl=document.createElement('span');
  topicEl.className='chat-topic-title task-title';
  topicEl.textContent=pureTitle;
  topicEl.title=pureTitle;
  line2.append(topicEl);
  const summary=String(task.summary_one_liner||'').trim();
  if(summary&&!isRedundantSummaryForTitle(summary,pureTitle)){
    const sep=document.createElement('span');
    sep.className='chat-summary-sep';
    sep.setAttribute('aria-hidden','true');
    sep.textContent='·';
    const sumEl=document.createElement('span');
    sumEl.className='chat-topic-summary task-topic-summary-text';
    sumEl.textContent=summary;
    sumEl.title=summary;
    line2.append(sep,sumEl)
  }
  if(state==='pending'||state==='running'||state==='unread'){
    const line2Right=document.createElement('span');
    line2Right.className='chat-line2-right';
    if(state==='pending'){
      const pill=document.createElement('span');
      pill.className='chat-status-pill is-pending';
      const pCount=Number(task.pending_approvals||0);
      pill.textContent=uiText('sidebar.groupQuickPending','待确认')+(pCount>0?' '+pCount:'');
      line2Right.append(pill)
    }else if(state==='running'){
      const pill=document.createElement('span');
      pill.className='chat-status-pill is-running';
      pill.textContent=uiText('sidebar.groupQuickRunning','进行中');
      line2Right.append(pill)
    }else if(state==='unread'){
      const uDot=document.createElement('span');
      uDot.className='chat-unread-dot';
      uDot.setAttribute('aria-label',uiText('sidebar.groupQuickUnread','未读'));
      line2Right.append(uDot)
    }
    line2.append(line2Right)
  }
  body.append(line1,line2);
  const hit=contentSearchHits.get(task.session_id);
  if(typeof hit?.snippet==='string'&&hit.snippet&&typeof taskSearchSnippet==='function'){
    body.append(taskSearchSnippet(hit,taskSearchQuery))
  }
  a.append(avatar,body);
  if(!creating)a.append(actions);
  attachChatTaskRowNavigation(a,task);
  attachRowSwipe(wrap,a,tray);
  wrap.append(tray,a);
  return wrap
}

function chatSubtopicRow(task,groupName){
  if(rowTitleEditSessionId===task.session_id&&!task.is_draft_creating)return rowTitleEditorNode(task);
  const creating=!!task.is_draft_creating;
  const active=creating?typeof draft!=='undefined'&&draft?.id===task.draft_id:task.session_id===selected;
  const state=groupTaskAttentionState(task);
  const wrap=document.createElement('div');
  wrap.className='task-swipe in-topic-group chat-subtopic-wrap'+(active?' has-selected':'');
  wrap.dataset.sessionId=task.session_id;
  wrap.dataset.groupId=taskGroupId(task);

  const {tray,actions}=buildGroupRowActionsAndTray(wrap,task);

  const a=document.createElement('a');
  a.className='task chat-subtopic-row has-group-meta'
    +(active?' selected':'')
    +(taskUnreadFlag(task)?' unread':'')
    +(task.board_archived?' archived':'')
    +(task.pinned?' pinned':'')
    +(state==='pending'?' is-pending':state==='running'?' is-running':'');
  a.href=creating
    ?(typeof boardListUrl==='function'?boardListUrl():boardPath('/'))
    :(typeof boardTaskUrl==='function'?boardTaskUrl(task.session_id):boardPath('/?task='+encodeURIComponent(task.session_id)));
  a.dataset.sessionId=task.session_id;
  a.setAttribute('aria-current',active?'true':'false');

  const main=document.createElement('div');
  main.className='chat-subtopic-main';
  const dot=document.createElement('span');
  dot.className='chat-subtopic-dot is-'+state;
  dot.setAttribute('aria-hidden','true');
  const pureTitle=safeCleanTopicTitle(task,groupName);
  const titleEl=document.createElement('span');
  titleEl.className='chat-subtopic-title task-title';
  titleEl.textContent=pureTitle;
  titleEl.title=pureTitle;
  main.append(dot,titleEl);
  if(state==='pending'){
    const tag=document.createElement('span');
    tag.className='chat-subtopic-state is-pending';
    const pCount=Number(task.pending_approvals||0);
    tag.textContent=uiText('sidebar.groupQuickPending','待确认')+(pCount>1?' '+pCount:'');
    main.append(tag)
  }else if(state==='running'){
    const tag=document.createElement('span');
    tag.className='chat-subtopic-state is-running';
    tag.textContent=uiText('sidebar.groupQuickRunning','进行中');
    main.append(tag)
  }
  const timeEl=document.createElement('span');
  timeEl.className='task-time chat-subtopic-time';
  timeEl.textContent=formatGroupRowTime(task);
  main.append(timeEl);
  a.append(main);
  const hit=contentSearchHits.get(task.session_id);
  if(typeof hit?.snippet==='string'&&hit.snippet&&typeof taskSearchSnippet==='function'){
    a.append(taskSearchSnippet(hit,taskSearchQuery))
  }
  if(!creating)a.append(actions);
  attachChatTaskRowNavigation(a,task);
  attachRowSwipe(wrap,a,tray);
  wrap.append(tray,a);
  return wrap
}

function isMultiGroupAutoExpanded(group){
  if(selectedGroupId&&selectedGroupId===group.gid)return true;
  if(taskSearchQuery.trim())return true;
  return group.items.some(task=>
    isGroupTaskPending(task)
    ||isGroupTaskRunning(task)
    ||Boolean(task.unread)
    ||task.session_id===selected
    ||Boolean(task.is_draft_creating)
    ||task.session_id===rowTitleEditSessionId
  )
}

function isMultiGroupExpanded(group){
  if(selectedGroupId&&selectedGroupId===group.gid)return true;
  if(taskSearchQuery.trim())return true;
  if(group.items.some(task=>task.is_draft_creating||task.session_id===rowTitleEditSessionId))return true;
  if(groupExpandOverrides.has(group.key))return Boolean(groupExpandOverrides.get(group.key));
  if(collapsedGroups.has(group.key))return false;
  return isMultiGroupAutoExpanded(group)
}

function multiGroupChatSection(group){
  const expanded=isMultiGroupExpanded(group);
  const section=document.createElement('section');
  section.className='topic-group chat-multi-group'+(expanded?' is-expanded':' collapsed')+(group.hasPending?' is-pending':group.hasRunning?' is-running':'');
  section.dataset.groupId=group.gid;

  const head=document.createElement('button');
  head.type='button';
  head.className='chat-group-head';
  head.setAttribute('aria-expanded',String(expanded));
  head.title=expanded?uiText('sidebar.collapseGroupTopics','收起子话题'):uiText('sidebar.expandGroupTopics','展开子话题');
  head.addEventListener('click',()=>toggleGroup(group.key,expanded));

  const groupState=group.hasPending?'pending':group.hasRunning?'running':group.unreadCount>0?'unread':'done';
  const avatar=createChatAvatar(group.name,group.sourceKind,groupState);
  const body=document.createElement('div');
  body.className='chat-card-body';

  const line1=document.createElement('div');
  line1.className='chat-card-line1';
  const nameEl=document.createElement('span');
  nameEl.className='chat-group-name';
  nameEl.textContent=group.name;
  nameEl.title=group.name;
  line1.append(nameEl);
  if(group.sourceKind==='feishu_dm'){
    const dmTag=document.createElement('span');
    dmTag.className='chat-kind-tag';
    dmTag.textContent='私聊';
    line1.append(dmTag)
  }

  const latestTask=group.latestTask||group.items[0];
  const buildGroupBadges=container=>{
    if(group.pendingCount>0){
      const pill=document.createElement('span');
      pill.className='chat-status-pill is-pending';
      pill.textContent=uiText('sidebar.groupQuickPending','待确认')+' '+group.pendingCount;
      container.append(pill)
    }else if(group.runningCount>0){
      const pill=document.createElement('span');
      pill.className='chat-status-pill is-running';
      pill.textContent=uiText('sidebar.groupQuickRunning','进行中')+(group.runningCount>1?' '+group.runningCount:'');
      container.append(pill)
    }else if(group.unreadCount>0){
      const badge=document.createElement('span');
      badge.className='chat-unread-badge';
      badge.textContent=String(group.unreadCount);
      badge.setAttribute('aria-label',uiText('sidebar.unreadCount','{count} 未读',{count:group.unreadCount}));
      container.append(badge)
    }
    const countPill=document.createElement('span');
    countPill.className='chat-topic-count-pill';
    countPill.textContent=uiText('sidebar.topicCount','{count} 话题',{count:group.items.length})+(expanded?' ▾':' ▸');
    container.append(countPill)
  };

  const right=document.createElement('span');
  right.className='chat-card-right';
  if(expanded)buildGroupBadges(right);
  const timeEl=document.createElement('span');
  timeEl.className='task-time chat-time';
  timeEl.textContent=formatGroupRowTime(latestTask);
  right.append(timeEl);
  line1.append(right);
  body.append(line1);

  if(!expanded){
    const line2=document.createElement('div');
    line2.className='chat-card-line2';
    const previewTitle=safeCleanTopicTitle(latestTask,group.name);
    const previewEl=document.createElement('span');
    previewEl.className='chat-latest-preview';
    const latestSummary=String(latestTask?.summary_one_liner||'').trim();
    previewEl.textContent=latestSummary&&!isRedundantSummaryForTitle(latestSummary,previewTitle)?(previewTitle+' · '+latestSummary):previewTitle;
    previewEl.title=previewEl.textContent;
    const line2Right=document.createElement('span');
    line2Right.className='chat-line2-right';
    buildGroupBadges(line2Right);
    line2.append(previewEl,line2Right);
    body.append(line2)
  }
  head.append(avatar,body);
  section.append(head);

  if(expanded){
    const tree=document.createElement('div');
    tree.className='chat-subtopics';
    for(const task of group.items)tree.append(chatSubtopicRow(task,group.name));
    section.append(tree)
  }
  return section
}

function buildGroupSectionWrapper(sectionClass,titleText,groups){
  const section=document.createElement('section');
  section.className='group-section '+sectionClass;
  const head=document.createElement('div');
  head.className='group-section-head';
  const label=document.createElement('span');
  label.className='group-section-title';
  label.textContent=titleText;
  const count=document.createElement('span');
  count.className='group-section-count';
  count.textContent=String(groups.length);
  head.append(label,count);
  section.append(head);
  for(const group of groups){
    section.append(group.items.length===1?singleGroupChatCard(group):multiGroupChatSection(group))
  }
  return section
}

function ungroupedChatSection(items){
  const key='__ungrouped__';
  const forceExpanded=Boolean(taskSearchQuery.trim())||items.some(task=>task.is_draft_creating||task.session_id===rowTitleEditSessionId);
  const expanded=forceExpanded||(groupExpandOverrides.has(key)?Boolean(groupExpandOverrides.get(key)):!collapsedGroups.has(key));
  const section=document.createElement('section');
  section.className='project-group topic-group topic-group-ungrouped'+(expanded?'':' collapsed');
  section.dataset.groupId='';
  const head=document.createElement('button');
  head.type='button';
  head.className='project-head';
  head.setAttribute('aria-expanded',String(expanded));
  const chevron=document.createElement('span');
  chevron.className='project-chevron';
  chevron.setAttribute('aria-hidden','true');
  chevron.textContent='›';
  const label=document.createElement('span');
  label.className='project-name';
  label.textContent=uiText('sidebar.otherLocalSessions','其他 / 本地会话');
  const count=document.createElement('span');
  count.className='project-count';
  count.textContent=String(items.length);
  head.append(chevron,label,count);
  head.addEventListener('click',()=>toggleGroup(key,expanded));
  const headRow=document.createElement('div');
  headRow.className='project-head-row';
  headRow.append(head);
  section.append(headRow);
  if(expanded){
    const children=document.createElement('div');
    children.className='project-children';
    for(const task of items){
      const row=listRow(task);
      row.classList.add('in-project','in-topic-group');
      children.append(row)
    }
    section.append(children)
  }
  return section
}

function groupedListRows(shown){
  const pinned=sortPinnedTasks(shown.filter(task=>task.pinned&&task.is_repo_integrator!==true));
  const pinnedIds=new Set(pinned.map(task=>task.session_id));
  const regular=shown.filter(task=>!pinnedIds.has(task.session_id));
  const nodes=[];
  if(pinned.length)nodes.push(pinnedSection(pinned));
  if(listMode==='group'){
    const byGroup=new Map();
    const ungrouped=[];
    for(const task of regular){
      const gid=taskGroupId(task);
      if(!gid){ungrouped.push(task);continue}
      if(!byGroup.has(gid))byGroup.set(gid,[]);
      byGroup.get(gid).push(task)
    }
    const groups=[...byGroup.entries()].map(([gid,items])=>{
      const byLatest=[...items].sort((a,b)=>promptTime(b)-promptTime(a)||a.session_id.localeCompare(b.session_id));
      const sortedItems=[...items].sort((a,b)=>
        (isGroupTaskPending(b)?1:0)-(isGroupTaskPending(a)?1:0)
        ||(isGroupTaskRunning(b)?1:0)-(isGroupTaskRunning(a)?1:0)
        ||promptTime(b)-promptTime(a)
        ||a.session_id.localeCompare(b.session_id)
      );
      const rawName=byLatest.find(x=>x.group_name)?.group_name||'';
      const name=safeCleanGroupName(rawName,gid);
      const sourceKind=byLatest.find(x=>x.source_kind)?.source_kind||'';
      const latestTask=byLatest[0];
      const latest=latestTask?promptTime(latestTask):0;
      const pendingCount=items.filter(isGroupTaskPending).length;
      const runningCount=items.filter(isGroupTaskRunning).length;
      const unreadCount=items.filter(task=>task.is_repo_integrator!==true&&task.unread).length;
      return {
        key:gid,gid,name,sourceKind,items:sortedItems,latestTask,latest,
        pendingCount,runningCount,unreadCount,
        hasPending:pendingCount>0,hasRunning:runningCount>0
      }
    });
    const attentionGroups=groups
      .filter(g=>g.hasPending||g.hasRunning)
      .sort((a,b)=>(b.hasPending?1:0)-(a.hasPending?1:0)||b.latest-a.latest||a.name.localeCompare(b.name,'zh-CN'));
    const chatGroups=groups
      .filter(g=>!g.hasPending&&!g.hasRunning)
      .sort((a,b)=>b.latest-a.latest||a.name.localeCompare(b.name,'zh-CN'));
    if(attentionGroups.length){
      nodes.push(buildGroupSectionWrapper('group-section-attention',uiText('sidebar.attentionSection','需关注 · 优先处理'),attentionGroups))
    }
    if(chatGroups.length){
      nodes.push(buildGroupSectionWrapper('group-section-chats',uiText('sidebar.chatsSection','群聊与私聊会话'),chatGroups))
    }
    if(ungrouped.length){
      const sortedUngrouped=[...ungrouped].sort((a,b)=>promptTime(b)-promptTime(a)||a.session_id.localeCompare(b.session_id));
      nodes.push(ungroupedChatSection(sortedUngrouped))
    }
    return nodes
  }
  if(listMode!=='project'){
    const sorted=[...regular].sort((a,b)=>promptTime(b)-promptTime(a)||a.session_id.localeCompare(b.session_id));
    for(const task of sorted)nodes.push(listRow(task));
    return nodes
  }
  const groups=new Map();
  for(const task of regular){
    const key=taskProjectKey(task);
    if(!groups.has(key))groups.set(key,[]);
    groups.get(key).push(task)
  }
  // Fixed order while sessions run: projects by name, sessions newest-created first.
  const created=task=>task.created_at||activityTime(task),byName=new Intl.Collator('zh-CN',{numeric:true,sensitivity:'base'});
  const ordered=[...groups.entries()].map(([key,items])=>({
    key,name:taskProjectName(items[0]),items:items.sort((a,b)=>created(b)-created(a)||a.session_id.localeCompare(b.session_id))
  })).sort((a,b)=>byName.compare(a.name,b.name)||byName.compare(a.key,b.key));
  for(const {key,name,items} of ordered){
    const collapsed=(collapsedProjects.has(key)||collapsedProjects.has(name))&&
      !items.some(task=>task.is_draft_creating||task.session_id===rowTitleEditSessionId)&&!taskSearchQuery.trim();
    const group=document.createElement('section');
    group.className='project-group'+(collapsed?' collapsed':'');
    const head=document.createElement('button');
    head.type='button';
    head.className='project-head';
    head.setAttribute('aria-expanded',String(!collapsed));
    head.title=collapsed?uiText('sidebar.expandProject','展开项目'):uiText('sidebar.collapseProject','折叠项目');
    const chevron=document.createElement('span');
    chevron.className='project-chevron';
    chevron.setAttribute('aria-hidden','true');
    chevron.textContent='›';
    const folder=document.createElement('span');
    folder.className='project-folder';
    folder.setAttribute('aria-hidden','true');
    folder.innerHTML='<svg viewBox="0 0 16 16"><path d="M1.8 4.2c0-.8.6-1.4 1.4-1.4h3l1.4 1.6h5.2c.8 0 1.4.6 1.4 1.4v6.3c0 .8-.6 1.4-1.4 1.4H3.2c-.8 0-1.4-.6-1.4-1.4z" fill="currentColor"/></svg>';
    const label=document.createElement('span');
    label.className='project-name';
    label.textContent=name;
    const count=document.createElement('span');
    count.className='project-count';
    const running=items.filter(task=>!task.board_archived&&isRunningListTask(task)).length,unread=items.filter(task=>task.is_repo_integrator!==true&&task.unread).length;
    count.textContent=items.length+(running?' · '+running+' 运行':'');
    head.append(chevron,folder,label);
    if(unread){
      const badge=document.createElement('span');
      badge.className='project-unread';
      badge.textContent=uiText('sidebar.unreadCount','{count} 未读',{count:unread});
      head.append(badge)
    }
    head.append(count);
    head.addEventListener('click',()=>toggleProject(key,name));
    const root=items.find(task=>task.project_root)?.project_root||items.find(task=>task.cwd)?.cwd||'';
    const add=document.createElement('button');
    add.type='button';
    add.className='project-new';
    add.textContent='＋';
    add.title=uiText('sidebar.newInProject','在「{name}」里新建会话',{name});
    add.setAttribute('aria-label',add.title);
    add.addEventListener('click',event=>{
      event.stopPropagation();
      const preferredHost='team';
      if(root)navigateToDraft({host:preferredHost,root,name,preserveHostIfExisting:true});else openNewTask({host:preferredHost})
    });
    const archivable=items.filter(task=>!task.is_draft_creating&&task.is_repo_integrator!==true);
    const allArchived=archivable.length>0&&archivable.every(task=>task.board_archived);
    const archive=document.createElement('button');
    archive.type='button';
    archive.className='project-archive';
    archive.textContent=allArchived?'恢复':'归档';
    archive.title=allArchived?uiText('sidebar.projectUnarchiveTitle','把这个项目的会话放回列表'):uiText('sidebar.projectArchiveTitle','归档这个项目下的业务会话（只在看板里隐藏；之后完成新一轮的会话会自动回来）');
    archive.hidden=!archivable.length;
    archive.addEventListener('click',event=>{
      event.stopPropagation();
      setProjectArchived(archivable.filter(task=>!!task.board_archived===allArchived),!allArchived,archive)
    });
    const headRow=document.createElement('div');
    headRow.className='project-head-row'+(allArchived?' archived':'');
    headRow.append(head,archive,add);
    group.append(headRow);
    if(!collapsed){
      const children=document.createElement('div');
      children.className='project-children';
      for(const task of items){
        const row=listRow(task);
        row.classList.add('in-project');
        const titleEl=row.querySelector('.task-title');
        if(titleEl&&task.is_repo_integrator!==true)titleEl.textContent=typeof cleanTaskTitle==='function'?cleanTaskTitle(task):(task.title||uiText('sidebar.untitledTask','未命名任务'));
        children.append(row)
      }
      group.append(children)
    }
    nodes.push(group);
  }
  return nodes;
}

const showArchivedKey='codex-session-board-show-archived';
const statusFilterKey='codex-session-board-status-filter';
const statusFilters=['all','running','pending','archived'];
let showArchived=false,hostFilter='all',statusFilter='all',taskSearchQuery='';
let persistedStatusFilter=statusFilter;

function normalizeStatusFilter(next){
  if(next==='unread')return 'running';
  return statusFilters.includes(next)?next:'all'
}

try{
  const saved=localStorage.getItem(statusFilterKey);
  statusFilter=normalizeStatusFilter(saved??(localStorage.getItem(showArchivedKey)==='true'?'archived':'all'));
  showArchived=statusFilter==='archived';
  persistedStatusFilter=saved??statusFilter;
}catch(e){}

function persistStatusFilter(){
  persistedStatusFilter=statusFilter;
  try{
    localStorage.setItem(statusFilterKey,statusFilter);
    localStorage.setItem(showArchivedKey,String(showArchived))
  }catch(e){}
}

function ordinaryListTasks(){
  return tasks.filter(task=>task&&task.is_repo_integrator!==true)
}

function pendingIntegratorTasks(){
  return tasks.filter(task=>task?.is_repo_integrator===true&&!task.board_archived&&isTaskPending(task))
}

const integratorDockTones=['pending','blocked','deploying','queued','idle'];
const integratorProjectOrder=new Intl.Collator('zh-CN',{numeric:true,sensitivity:'base'});
let integratorDockExpanded=false,integratorDockAnchor=null;

function integratorDockTone(info,task){
  if(isTaskPending(task))return 'pending';
  if(info.status==='blocked'||info.status==='deploying')return info.status;
  return info.status==='queued'||info.pending||info.pending_merge_count>0||info.pending_deploy_count>0?'queued':'idle'
}

function integratorDockSummary(tone,entries){
  const count=entries.filter(entry=>entry.tone===tone).length;
  if(tone==='pending')return uiText('integratorDock.pending','{count} 个待处理',{count});
  if(tone==='blocked')return uiText('integratorDock.blocked','{count} 个受阻',{count});
  if(tone==='deploying')return uiText('integratorDock.deploying','{count} 个发布中',{count});
  if(tone==='idle')return uiText('integratorDock.idle','全部空闲');
  const merge=entries.reduce((sum,{info})=>sum+(Number(info.pending_merge_count)||0),0);
  const deploy=entries.reduce((sum,{info})=>sum+(Number(info.pending_deploy_count)||0),0);
  return [
    merge&&uiText('integratorDock.pendingMerge','待合回 {count}',{count:merge}),
    deploy&&uiText('integratorDock.pendingDeploy','待部署 {count}',{count:deploy}),
  ].filter(Boolean).join(' · ')||uiText('integratorDock.queued','{count} 个排队',{count})
}

function integratorDockRow(id){
  const row=document.createElement('a');
  row.className='integrator-dock-row';
  row.dataset.sessionId=id;
  row.href=typeof boardTaskUrl==='function'?boardTaskUrl(id):boardPath('/?task='+encodeURIComponent(id));
  row.addEventListener('click',event=>{
    if(event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;
    event.preventDefault();
    navigateToTask(id)
  });
  const dot=document.createElement('span');
  dot.className='integrator-dock-dot';
  dot.setAttribute('aria-hidden','true');
  const text=document.createElement('span');
  text.className='integrator-dock-row-text';
  const name=document.createElement('span');
  name.className='integrator-dock-project';
  const subtitle=document.createElement('span');
  subtitle.className='integrator-dock-subtitle';
  text.append(name,subtitle);
  row.append(dot,text);
  return row
}

function renderIntegratorDock(){
  const dock=typeof $==='function'?$('integrator-dock'):null;
  if(!dock)return;
  const entries=tasks.filter(task=>task?.is_repo_integrator===true).map(task=>{
    const info=worktreeIntegratorInfo(task);
    return {
      id:task.session_id,name:taskProjectName(task),info,tone:integratorDockTone(info,task),
      pendingLabel:integratorPendingLabel(task),
    }
  });
  dock.hidden=!entries.length;
  const rows=$('integrator-dock-list');
  const toggle=$('integrator-dock-toggle');
  if(integratorDockAnchor!==selected)integratorDockAnchor=null;
  const expanded=entries.length>0&&integratorDockExpanded;
  rows.hidden=!expanded;
  toggle.setAttribute('aria-expanded',String(expanded));
  if(!entries.length){
    if(rows.children.length)rows.replaceChildren();
    return
  }
  toggle.onclick||=()=>{
    integratorDockExpanded=!integratorDockExpanded;
    integratorDockAnchor=null;
    renderIntegratorDock()
  };
  toggle.title=expanded
    ?uiText('integratorDock.collapse','收起集成与发布')
    :uiText('integratorDock.expand','展开集成与发布');
  toggle.dataset.tone=integratorDockTones.find(tone=>entries.some(entry=>entry.tone===tone));
  $('integrator-dock-title').textContent=uiText('integratorDock.title','集成与发布');
  $('integrator-dock-count').textContent=String(entries.length);
  const summary=$('integrator-dock-summary');
  const summaryText=integratorDockSummary(toggle.dataset.tone,entries);
  if(summary.textContent!==summaryText)summary.textContent=summaryText;
  summary.title=summaryText;
  if(!expanded)return;
  entries.sort((a,b)=>integratorDockTones.indexOf(a.tone)-integratorDockTones.indexOf(b.tone)||
    integratorProjectOrder.compare(a.name,b.name)||a.id.localeCompare(b.id));
  const existing=new Map(Array.from(rows.children,row=>[row.dataset.sessionId,row]));
  const activeRow=document.activeElement;
  let anchorRow;
  entries.forEach(({id,name,info,tone,pendingLabel},index)=>{
    const row=existing.get(id)||integratorDockRow(id);
    existing.delete(id);
    const current=id===selected;
    row.dataset.tone=tone;
    row.setAttribute('aria-current',current?'page':'false');
    const [nameEl,subtitleEl]=row.children[1].children;
    if(nameEl.textContent!==name)nameEl.textContent=nameEl.title=name;
    const subtitle=worktreeIntegratorSubtitle(info)+(pendingLabel?' · '+pendingLabel:'');
    if(subtitleEl.textContent!==subtitle)subtitleEl.textContent=subtitleEl.title=subtitle;
    if(rows.children[index]!==row)rows.insertBefore(row,rows.children[index]||null);
    if(id===integratorDockAnchor)anchorRow=row
  });
  for(const row of existing.values())row.remove();
  if(activeRow?.parentNode===rows&&document.activeElement!==activeRow)activeRow.focus({preventScroll:true});
  if(anchorRow){
    anchorRow.scrollIntoView?.({block:'nearest'});
    integratorDockAnchor=null
  }
}

function revealIntegratorDock(id){
  integratorDockExpanded=true;
  integratorDockAnchor=id;
  renderIntegratorDock()
}

function unarchivedPool(){
  const archived=statusFilter==='archived'||showArchived;
  return ordinaryListTasks().filter(task=>!!task.board_archived===archived)
}

function matchesStatusFilter(task){
  if(statusFilter==='archived')return true;
  if(listMode==='group'&&groupQuickFilter!=='all'){
    if(groupQuickFilter==='pending')return isGroupTaskPending(task);
    if(groupQuickFilter==='running')return isGroupTaskRunning(task);
    if(groupQuickFilter==='unread')return Boolean(task?.unread);
  }
  if(statusFilter==='all')return true;
  if(statusFilter==='running')return isRunningListTask(task);
  if(statusFilter==='pending')return isTaskPending(task);
  return true
}

function isRunningListTask(task){
  if(!task||isTaskPending(task))return false;
  return task.status==='running'||task.status==='launching'||!!task.is_draft_creating
    ||hasActiveAsyncWatch(task)||isNonTerminalAutoProgress(task)
}

function filteredTaskPool(pool=unarchivedPool()){
  if(hostFilter!=='all')pool=pool.filter(task=>(task.provider||'codex')===hostFilter);
  if(listMode==='group'&&selectedGroupId)pool=pool.filter(task=>taskGroupId(task)===selectedGroupId);
  if(taskSearchQuery.trim())pool=pool.filter(matchesTaskListSearch);
  return pool
}

function visibleTasks(){
  const pool=unarchivedPool();
  const includePendingIntegrators=statusFilter==='pending'||(listMode==='group'&&groupQuickFilter==='pending');
  return filteredTaskPool(includePendingIntegrators?pool.concat(pendingIntegratorTasks()):pool).filter(matchesStatusFilter);
}

const pendingPinOverrides=new Map(),pendingTitleOverrides=new Map();
const pendingAutoDeployOverrides=new Map();
const SESSION_MUTATION_SETTLE_MS=5000;

function applySessionFieldPatch(task,patch,group){
  if(!group)Object.assign(task,patch);
  else if(task[group])task[group]={...task[group],...patch}
}

function sessionMutationBusy(overrides,id){
  const entry=overrides.get(archiveOverrideKey(archiveScope(),id));
  return !!entry&&!entry.settled
}

function applySessionListOverrides(items,{scope=archiveScope(),authoritative=true,startedAt=Date.now()}={}){
  let visible=applyPendingArchiveOverrides(items,{scope,authoritative});
  for(const overrides of [pendingPinOverrides,pendingTitleOverrides,pendingAutoDeployOverrides]){
    for(const [key,entry] of overrides){
      if(entry.scope===scope&&entry.settled&&startedAt>=entry.expiresAt)overrides.delete(key);
    }
    visible=visible.map(task=>{
      if(!task)return task;
      const key=archiveOverrideKey(scope,task.session_id);
      const entry=overrides.get(key);
      if(!entry)return task;
      if(authoritative&&entry.settled&&(!entry.group||startedAt>=entry.settledAt)&&entry.matches(task,entry.patch)){
        overrides.delete(key);
        return task
      }
      if(entry.group&&!task[entry.group])return task;
      const updated={...task};
      applySessionFieldPatch(updated,entry.patch,entry.group);
      return updated
    })
  }
  return typeof applyMarkedReadStamps==='function'?applyMarkedReadStamps(visible,scope,authoritative,startedAt):visible
}

function reportSessionMutationError(message,scope){
  const toast=globalThis.Tatai?.toast;
  if(archiveScope()===scope||typeof toast?.show!=='function')showListNotice(message);
  toast?.show?.(message,'error')
}

function updateComputerSnapshotTask(scope,id,update){
  if(typeof computerSnapshots==='undefined'||typeof computerCacheScope!=='function')return;
  for(const [computer,snapshot] of computerSnapshots){
    if(computerCacheScope(computer)!==scope)continue;
    const task=snapshot.tasks?.find(item=>item?.session_id===id);
    if(task)update(task)
  }
}

function renderListPreservingTitleInput(){
  const input=isRowTitleEditMounted()?findRowTitleInput():null;
  if(!input){renderList();return}
  const focused=typeof document!=='undefined'&&document.activeElement===input;
  const {selectionStart,selectionEnd,selectionDirection}=input;
  rowTitleEditDraft=input.value;
  restoredRowTitleInput=input;
  try{renderList(false,true)}finally{restoredRowTitleInput=null}
  if(focused&&findRowTitleInput()===input){
    input.focus?.({preventScroll:true});
    input.setSelectionRange?.(selectionStart,selectionEnd,selectionDirection)
  }
}

function renderSessionMutation(id){
  listSignature='';
  renderListPreservingTitleInput();
  if(typeof showTask==='function'&&selected===id)showTask()
}

async function changeSessionFields(id,overrides,makePatch,matches,send,onStart,onError,group){
  const scope=archiveScope(),key=archiveOverrideKey(scope,id);
  const task=tasks.find(item=>item.session_id===id);
  if(!task||task.is_draft_creating||sessionMutationBusy(overrides,id))return false;
  const previous=overrides.get(key);
  const patch=makePatch(task);
  const fields=group?task[group]:task;
  const confirmed=Object.fromEntries(Object.keys(patch).map(field=>[field,fields[field]]));
  const entry={scope,patch,confirmed,matches,group,settled:false,expiresAt:Infinity};
  overrides.set(key,entry);
  const sendRequest=archiveRequest();
  const signal=globalThis.AbortSignal?.timeout?.(20000);
  const request=(url,options)=>sendRequest(url,{...options,signal});
  const activeTask=()=>archiveScope()===scope?tasks.find(item=>item.session_id===id):null;
  onStart?.();
  applySessionFieldPatch(task,patch,group);
  renderSessionMutation(id);
  try{
    entry.patch=await send(request,patch,scope);
  }catch(error){
    if(previous&&Date.now()<previous.expiresAt)overrides.set(key,previous);
    else overrides.delete(key);
    const current=activeTask();
    if(current)applySessionFieldPatch(current,confirmed,group);
    if(archiveScope()===scope)renderSessionMutation(id);
    onError(signal?.aborted?Error('请求超时，请重试'):error,scope);
    return false
  }
  entry.confirmed=entry.patch;
  entry.settled=true;
  entry.settledAt=Date.now();
  entry.expiresAt=entry.settledAt+SESSION_MUTATION_SETTLE_MS;
  updateComputerSnapshotTask(scope,id,item=>applySessionFieldPatch(item,entry.patch,group));
  const current=activeTask();
  if(current)applySessionFieldPatch(current,entry.patch,group);
  if(archiveScope()===scope)renderSessionMutation(id);
  return true
}

async function setWorktreeAutoDeploy(id,enabled){
  if(!supportsAutoDeployToggle(tasks.find(task=>task.session_id===id)))return false;
  let saved=enabled;
  const ok=await changeSessionFields(
    id,pendingAutoDeployOverrides,()=>({auto_deploy_after_merge:enabled}),
    (task,patch)=>task.worktree?.auto_deploy_after_merge===patch.auto_deploy_after_merge,
    async(request,patch)=>{
      const response=await request('/api/sessions/'+encodeURIComponent(id)+'/worktree/settings',{
        method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(patch)
      });
      const data=await readJson(response);
      if(!response.ok||data?.ok===false)throw Error(data?.error||'HTTP '+response.status);
      const setting=data?.worktree?.auto_deploy_after_merge;
      if(typeof setting==='boolean')saved=setting;
      return {auto_deploy_after_merge:saved}
    },
    null,(error,scope)=>reportSessionMutationError('保存合回后自动部署设置失败：'+error.message,scope),
    'worktree'
  );
  if(ok)globalThis.Tatai?.toast?.show?.(saved?'已开启本会话合回后自动部署':'已关闭本会话合回后自动部署','success');
  return ok
}

function setPinned(id,pinned){
  return changeSessionFields(
    id,pendingPinOverrides,
    ()=>({pinned,pinned_at:pinned?Date.now()/1000:undefined}),
    (task,patch)=>!!task.pinned===patch.pinned,
    async(request,patch,scope)=>{
      const response=await request('/api/sessions/'+id+'/pin',{
        method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({pinned})
      });
      if(response.status===404||response.status===405){
        if(archiveScope()===scope&&typeof Tatai!=='undefined'&&Tatai.capabilities)Tatai.capabilities.set({pin:false});
        throw Error('当前设备不支持置顶')
      }
      if(!response.ok)throw Error(response.status===403?uiText('sidebar.pinGatewayDenied','看板网关未放行置顶，请更新网关'):'HTTP '+response.status);
      let data={};
      try{data=await readJson(response)}catch(e){}
      return {...patch,pinned_at:pinned&&typeof data.pinned_at==='number'?data.pinned_at:patch.pinned_at}
    },
    null,(error,scope)=>reportSessionMutationError(uiText(
      pinned?'sidebar.pinFailed':'sidebar.unpinFailed',
      (pinned?'置顶':'取消置顶')+'失败：{error}',{error:error.message}
    ),scope)
  )
}

const pendingArchiveOverrides=new Map();
const ARCHIVE_SETTLE_MS=3000;
let nextArchiveRequestId=0;

function archiveScope(){
  return typeof activeComputerScope==='function'?activeComputerScope():''
}

function archiveOverrideKey(scope,id){
  return scope+id
}

function applyPendingArchiveOverrides(list,{scope=archiveScope(),authoritative=true}={}){
  const now=Date.now();
  for(const [key,entry] of pendingArchiveOverrides){
    if(entry.settled&&now>=entry.expiresAt)pendingArchiveOverrides.delete(key);
  }
  return list.map(task=>{
    if(!task)return task;
    const key=archiveOverrideKey(scope,task.session_id);
    const entry=pendingArchiveOverrides.get(key);
    if(!entry)return task;
    if(authoritative&&entry.settled&&!!task.board_archived===entry.archived){
      pendingArchiveOverrides.delete(key);
      return task
    }
    return {...task,board_archived:entry.archived}
  })
}

// Used by all list snapshot writers, including the draft creation path.
function archiveSnapshotTasks(list,scope=archiveScope()){
  return list.map(task=>{
    if(!task)return task;
    const key=archiveOverrideKey(scope,task.session_id);
    const entry=pendingArchiveOverrides.get(key);
    const snapshot={...task,board_archived:entry?.confirmed.archived??task.board_archived,
      ...pendingPinOverrides.get(key)?.confirmed,...pendingTitleOverrides.get(key)?.confirmed};
    const autoDeploy=pendingAutoDeployOverrides.get(key);
    if(autoDeploy)applySessionFieldPatch(snapshot,autoDeploy.confirmed,'worktree');
    return typeof confirmedReadSnapshot==='function'?confirmedReadSnapshot(snapshot,scope):snapshot
  })
}

function renderArchiveState(ids){
  listSignature='';
  renderList();
  if(typeof showTask==='function'&&ids.includes(selected))showTask()
}

function beginArchiveChange(task,archived,scope){
  const id=task.session_id,key=archiveOverrideKey(scope,id);
  const previous=pendingArchiveOverrides.get(key);
  const entry={
    archived,reqId:++nextArchiveRequestId,settled:false,expiresAt:Infinity,
    confirmed:previous?.confirmed||{archived:!!task.board_archived},
    request:null,
  };
  pendingArchiveOverrides.set(key,entry);
  task.board_archived=archived;
  return {id,key,entry,previous}
}

function archiveRequest(){
  const net=typeof Tatai!=='undefined'?Tatai.net:null;
  const transport=net?.transport;
  return transport?transport.request.bind(transport):net?.request?net.request.bind(net):fetch
}

function sendArchiveChange({id,key,entry,previous},scope,request){
  const current=()=>pendingArchiveOverrides.get(key)?.reqId===entry.reqId;
  const run=async()=>{
    try{
      const response=await request('/api/sessions/'+id+'/archive',{
        method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({archived:entry.archived})
      });
      if(!response.ok)throw Error(response.status===403
        ?uiText('sidebar.archiveGatewayDenied','看板网关未放行归档，请更新网关')
        :'HTTP '+response.status);
      entry.confirmed.archived=entry.archived;
      if(typeof computerSnapshots!=='undefined'&&typeof computerCacheScope==='function'){
        for(const [computer,snapshot] of computerSnapshots){
          if(computerCacheScope(computer)!==scope)continue;
          const task=snapshot.tasks?.find(item=>item?.session_id===id);
          if(task)task.board_archived=entry.archived
        }
      }
      if(current()){
        entry.settled=true;
        entry.expiresAt=Date.now()+ARCHIVE_SETTLE_MS;
      }
    }catch(error){
      if(!current())return null;
      pendingArchiveOverrides.delete(key);
      if(archiveScope()!==scope)return null;
      const task=tasks.find(item=>item.session_id===id);
      if(task)task.board_archived=entry.confirmed.archived;
      renderArchiveState([id]);
      return error
    }
    return null
  };
  // Send rapid archive/restore writes to the same session in click order.
  entry.request=previous?.request&&!previous.settled?previous.request.then(run):run();
  return entry.request
}

async function setArchived(id,archived,button){
  const task=tasks.find(x=>x.session_id===id);
  if(!task||task.is_draft_creating||task.is_repo_integrator===true)return;
  const scope=archiveScope(),request=archiveRequest();
  if(button)button.disabled=true;
  const change=beginArchiveChange(task,archived,scope);
  renderArchiveState([id]);
  const error=await sendArchiveChange(change,scope,request);
  if(button)button.disabled=false;
  if(error&&archiveScope()===scope)showListNotice(uiText(
    archived?'sidebar.archiveFailed':'sidebar.unarchiveFailed',
    (archived?'归档':'恢复')+'失败：{error}',{error:error.message}
  ))
}

// A short message above the list that survives the list re-rendering under it.
let listNotice='',listNoticeTimer=0;

function showListNotice(text){
  listNotice=text;
  clearTimeout(listNoticeTimer);
  listNoticeTimer=setTimeout(()=>{listNotice='';listSignature='';renderList()},8000);
  listSignature='';
  renderList()
}

async function setProjectArchived(items,archived,button){
  items=items.filter(task=>!task.is_draft_creating&&task.is_repo_integrator!==true);
  if(!items.length)return;
  const scope=archiveScope(),request=archiveRequest();
  if(button)button.disabled=true;
  const changes=items.map(task=>beginArchiveChange(task,archived,scope));
  renderArchiveState(changes.map(change=>change.id));
  const results=await Promise.all(changes.map(change=>sendArchiveChange(change,scope,request)));
  if(button)button.disabled=false;
  const failed=results.filter(Boolean);
  if(failed.length&&archiveScope()===scope){
    const detail=failed.length===1?failed[0].message:failed.length+' 个会话没有处理成功，请稍后重试';
    showListNotice((archived?'归档':'恢复')+'失败：'+detail)
  }
}

const readAllPendingScopes=new Set();

async function markAllVisibleRead(unread,button){
  const scope=archiveScope();
  if(readAllPendingScopes.has(scope))return;
  readAllPendingScopes.add(scope);
  setReadAllButtonBusy(button,true);
  const requests=unread.map(task=>markRead(task.session_id,{quiet:true,redraw:false}));
  redrawMarkedReads();
  const results=await Promise.all(requests);
  readAllPendingScopes.delete(scope);
  if(archiveScope()===scope){
    setReadAllButtonBusy(button,false);
    listSignature='';
    redrawMarkedReads()
  }
  const failed=results.filter(ok=>!ok).length;
  if(failed)reportSessionMutationError(failed+' 条会话标为已读失败，请重试',scope)
}

function setReadAllButtonBusy(button,pending){
  if(!button)return;
  button.disabled=pending;
  button.classList?.toggle?.('is-action-busy',pending);
  button.setAttribute?.('aria-busy',String(pending));
  button.textContent=pending?uiText('sidebar.readAllBusy','正在标为已读…'):uiText('sidebar.readAll','全部已读')
}

function clearSidebarFilterSlots(){
  if(typeof $!=='function')return;
  for(const id of ['host-filters-slot','status-filters-slot']){
    const slot=$(id);
    if(slot){
      slot.replaceChildren();
      slot.hidden=true
    }
  }
  const quickSlot=$('list-quick-utils');
  if(quickSlot)quickSlot.replaceChildren()
}

function listTools(mountStatusFilters=true){
  const ordinary=ordinaryListTasks();
  const pool=unarchivedPool(),byHost=new Map();
  for(const t of pool){
    const p=t.provider||'codex';
    byHost.set(p,(byHost.get(p)||0)+1)
  }
  const hostNodes=[];
  const filterSlot=typeof $==='function'?$('host-filters-slot'):null;
  if(byHost.size>1||hostFilter!=='all'){
    const bar=document.createElement('div');
    bar.className='host-filters';
    bar.setAttribute('role','group');
    bar.setAttribute('aria-label',uiText('filters.hostAria','按应用筛选'));
    for(const [key,label] of [['all',uiText('common.all','全部')],['codex','Codex'],['claude','Claude'],['antigravity','Antigravity'],['trae','TRAE']]){
      const count=key==='all'?pool.length:(byHost.get(key)||0);
      if(key!=='all'&&!count&&hostFilter!==key)continue;
      const b=document.createElement('button');
      b.type='button';
      b.className='host-filter';
      b.dataset.host=key;
      b.setAttribute('aria-pressed',String(hostFilter===key));
      if(key!=='all')b.append(hostIcon(key));
      const cnt=document.createElement('span');
      cnt.className='cnt';
      cnt.textContent=String(count);
      b.append(document.createTextNode(label+' '),cnt);
      b.addEventListener('click',()=>{
        setHostFilter(hostFilter===key&&key!=='all'?'all':key)
      });
      bar.append(b)
    }
    if(filterSlot){
      filterSlot.replaceChildren(bar);
      filterSlot.hidden=false
    }else hostNodes.push(bar)
  }else if(filterSlot){
    filterSlot.replaceChildren();
    filterSlot.hidden=true
  }

  const quickSlot=typeof $==='function'?$('list-quick-utils'):null;
  if(quickSlot){
    const items=[];
    const unread=visibleTasks().filter(task=>task.unread);
    const readingAll=readAllPendingScopes.has(archiveScope());
    if(statusFilter!=='running'&&(unread.length||readingAll)){
      const b=document.createElement('button');
      b.type='button';
      b.className='read-all';
      setReadAllButtonBusy(b,readingAll);
      b.title=readingAll?b.textContent:'将当前列表中的 '+unread.length+' 条未读会话标为已读';
      b.addEventListener('click',()=>markAllVisibleRead(visibleTasks().filter(task=>task.unread),b));
      items.push(b)
    }
    const projects=listMode==='project'&&statusFilter!=='archived'?pool.filter(task=>!task.pinned):[];
    if(projects.length){
      const allCollapsed=projects.every(task=>collapsedProjects.has(taskProjectKey(task))||collapsedProjects.has(taskProjectName(task)));
      const b=document.createElement('button');
      b.type='button';
      b.textContent=allCollapsed?uiText('sidebar.expandAll','全部展开'):uiText('sidebar.collapseAll','全部折叠');
      b.addEventListener('click',()=>setAllProjects(!allCollapsed));
      items.push(b)
    }
    const excludedArchivedAll=typeof serverExcludedArchivedCount==='function'?serverExcludedArchivedCount('all'):0;
    const archivedCount=excludedArchivedAll+ordinary.filter(task=>task.board_archived).length;
    if(archivedCount||showArchived){
      const b=document.createElement('button');
      b.type='button';
      b.className='archive-toggle';
      b.setAttribute('aria-pressed',String(showArchived));
      b.textContent=showArchived?'返回列表':'归档箱 ('+archivedCount+')';
      b.addEventListener('click',()=>setStatusFilter(showArchived?'all':'archived'));
      items.push(b)
    }
    const children=[];
    items.forEach((btn,idx)=>{
      if(idx>0){
        const s=document.createElement('span');
        s.className='util-sep';
        s.textContent='·';
        children.push(s)
      }
      children.push(btn)
    });
    quickSlot.replaceChildren(...children)
  }

  const activeByHost=ordinary.filter(t=>!t.board_archived&&(hostFilter==='all'||(t.provider||'codex')===hostFilter));
  const archivedAll=ordinary.filter(t=>!!t.board_archived&&(hostFilter==='all'||(t.provider||'codex')===hostFilter));
  const excludedArchivedByHost=typeof serverExcludedArchivedCount==='function'?serverExcludedArchivedCount(hostFilter):0;
  const pendingIntegratorsByHost=pendingIntegratorTasks().filter(t=>hostFilter==='all'||(t.provider||'codex')===hostFilter);
  const statusCounts={
    all:activeByHost.length,
    running:activeByHost.filter(isRunningListTask).length,
    pending:activeByHost.filter(isTaskPending).length+pendingIntegratorsByHost.length,
    unread:activeByHost.filter(t=>!!t.unread).length,
    archived:excludedArchivedByHost+archivedAll.length
  };
  const statusBar=document.createElement('div');
  statusBar.className='status-filters';
  statusBar.setAttribute('role','group');
  statusBar.setAttribute('aria-label',uiText('filters.statusAria','按状态筛选'));
  if(listMode==='group'&&statusFilter!=='archived'){
    const quickBar=document.createElement('div');
    quickBar.className='group-quick-filters';
    quickBar.id='group-quick-filters';
    quickBar.setAttribute('role','group');
    quickBar.setAttribute('aria-label',uiText('filters.statusAria','按状态筛选'));
    const quickCounts={
      all:activeByHost.length,
      pending:activeByHost.filter(isGroupTaskPending).length+pendingIntegratorsByHost.length,
      running:activeByHost.filter(isGroupTaskRunning).length,
      unread:activeByHost.filter(t=>Boolean(t.unread)).length,
    };
    for(const [key,labelKey,fallback] of [
      ['all','sidebar.groupQuickAll','全部'],
      ['pending','sidebar.groupQuickPending','待确认'],
      ['running','sidebar.groupQuickRunning','进行中'],
      ['unread','sidebar.groupQuickUnread','未读'],
    ]){
      const b=document.createElement('button');
      b.type='button';
      b.className='group-quick-filter'+(key==='pending'&&quickCounts.pending?' has-attention':'');
      b.dataset.quickFilter=key;
      b.dataset.status=key;
      b.setAttribute('aria-pressed',String(groupQuickFilter===key));
      b.append(document.createTextNode(uiText(labelKey,fallback)));
      const count=quickCounts[key];
      if(key==='all'||count>0){
        const c=document.createElement('span');
        c.className='filter-count';
        c.textContent=String(count);
        b.append(c)
      }
      b.addEventListener('click',()=>setGroupQuickFilter(key));
      quickBar.append(b)
    }
    statusBar.replaceChildren(quickBar);
    statusBar.className='group-quick-filters-wrap'
  }else{
    for(const [key,labelKey,fallback] of [
      ['all','filters.statusAll','全部'],
      ['running','filters.statusRunning','运行中'],
      ['pending','filters.statusPending','待处理'],
      ['archived','filters.statusArchived','已归档']
    ]){
      const b=document.createElement('button');
      b.type='button';
      b.className='status-filter'+(key==='pending'&&statusCounts.pending?' has-attention':'')+(key==='archived'?' status-filter-archived':'');
      b.dataset.status=key;
      b.setAttribute('aria-pressed',String(statusFilter===key));
      b.append(document.createTextNode(uiText(labelKey,fallback)));
      const count=statusCounts[key];
      if(key==='archived'||(key!=='all'&&count>0)){
        const badge=document.createElement('span');
        badge.className='filter-count';
        badge.textContent=String(count);
        b.append(badge)
      }
      if(key==='running'&&statusCounts.unread>0){
        const badge=document.createElement('span');
        badge.className='filter-unread-count';
        badge.textContent=String(statusCounts.unread);
        b.append(badge);
        b.title=uiText('filters.runningWithUnread','运行中 {running} · 刚完成未读 {unread}',statusCounts);
        b.setAttribute('aria-label',b.title);
      }
      b.addEventListener('click',()=>{
        setStatusFilter(statusFilter===key&&key!=='all'?'all':key)
      });
      statusBar.append(b)
    }
  }
  const archivedBanner=statusFilter==='archived'?[Object.assign(document.createElement('div'),{className:'archived-banner',textContent:uiText('sidebar.archivedHint','已归档会话仅在看板隐藏，点击「恢复」可立即放回列表')})]:[];
  const notice=listNotice?[Object.assign(document.createElement('div'),{className:'list-notice',textContent:listNotice,role:'alert'})]:[];
  const groupNodes=[];
  if(listMode==='group'){
    const activeGroupNames=new Map();
    for(const task of pool){
      const gid=taskGroupId(task);
      if(!gid)continue;
      if(!activeGroupNames.has(gid)||task.group_name)activeGroupNames.set(gid,safeCleanGroupName(task.group_name,gid))
    }
    if(selectedGroupId&&!activeGroupNames.has(selectedGroupId))selectedGroupId='';
    if(selectedGroupId){
      const chipBar=document.createElement('div');
      chipBar.className='group-active-filter-bar';
      const label=document.createElement('span');
      label.className='group-active-filter-name';
      label.textContent=activeGroupNames.get(selectedGroupId)||selectedGroupId;
      const clearBtn=document.createElement('button');
      clearBtn.type='button';
      clearBtn.className='group-active-filter-clear';
      clearBtn.textContent=uiText('sidebar.clearGroupFilter','查看全部群');
      clearBtn.addEventListener('click',()=>setGroupFilter(''));
      chipBar.append(label,clearBtn);
      groupNodes.push(chipBar)
    }
  }
  const statusSlot=typeof $==='function'?$('status-filters-slot'):null;
  const inlineStatusNodes=[];
  if(statusSlot){
    if(mountStatusFilters){
      statusSlot.replaceChildren(statusBar,...groupNodes);
      statusSlot.hidden=false
    }else{
      statusSlot.replaceChildren();
      statusSlot.hidden=true
    }
  }else if(mountStatusFilters){
    inlineStatusNodes.push(statusBar,...groupNodes)
  }
  return [...hostNodes,...inlineStatusNodes,...archivedBanner,...notice];
}

function setAllProjects(collapse){
  cancelRowTitleEdit(false);
  collapsedProjects=collapse?new Set(unarchivedPool().map(taskProjectKey)):new Set();
  try{
    localStorage.setItem(collapsedProjectsKey,JSON.stringify([...collapsedProjects]))
  }catch(e){}
  listSignature='';
  renderList()
}

let savedListScrollTop=0,listScrollFrame=0,restoringListScroll=false;

function isMobileLayout(){return matchMedia('(max-width:760px)').matches}

function isListVisible(){
  return !isMobileLayout()||!$('shell').classList.contains('mobile-detail')
}

function hasListRows(){
  return list.childElementCount>0&&!list.firstElementChild?.classList?.contains('sidebar-empty')&&!list.firstElementChild?.classList?.contains('board-loading-list')
}

function loadingListNode(label){
  const wrap=document.createElement('div');
  wrap.className='board-loading-list';
  wrap.setAttribute('role','status');
  wrap.setAttribute('aria-live','polite');
  const head=document.createElement('div');
  head.className='board-loading-head';
  const spin=document.createElement('span');
  spin.className='board-loading-spinner';
  spin.setAttribute('aria-hidden','true');
  const text=document.createElement('span');
  text.textContent=label||uiText('sidebar.loadingTasks','正在加载会话列表…');
  head.append(spin,text);
  wrap.append(head);
  const widths=['78%','64%','84%','70%','60%','74%'];
  for(const w of widths){
    const row=document.createElement('div');
    row.className='computer-skeleton-row';
    const l1=document.createElement('div');
    l1.className='computer-skeleton-line is-title';
    l1.style.width=w;
    const l2=document.createElement('div');
    l2.className='computer-skeleton-line is-meta';
    row.append(l1,l2);
    wrap.append(row)
  }
  return wrap
}

function saveListScroll(){
  if(isListVisible()&&hasListRows()&&!(listScrollFrame&&list.scrollTop===0&&savedListScrollTop>0))savedListScrollTop=list.scrollTop
}

function emptyListText(hasOrdinaryTasks){
  if(contentSearchLoading)return uiText('sidebar.searchMessagesLoading','正在搜索消息内容…');
  if(taskSearchQuery.trim())return uiText('sidebar.emptySearch','没有找到匹配「{query}」的会话。',{query:taskSearchQuery.trim()});
  if(!hasOrdinaryTasks)return uiText('sidebar.emptyAll','还没有新任务。在已接入的 Codex、TRAE、Claude 或 Antigravity 对话中发送指令后，这里会自动出现。');
  if(statusFilter==='archived')return uiText('sidebar.emptyArchived','还没有已归档的会话。');
  return uiText('sidebar.emptyFiltered','当前筛选下没有会话。')
}

function emptyListNode(hasOrdinaryTasks){
  const box=document.createElement('div');
  box.className='sidebar-empty';
  if(contentSearchLoading)box.setAttribute('role','status');
  box.append(document.createTextNode(emptyListText(hasOrdinaryTasks)));
  if(!hasOrdinaryTasks&&!taskSearchQuery.trim()&&typeof openNewTask==='function'){
    const btn=document.createElement('button');
    btn.type='button';
    btn.className='sidebar-empty-action';
    btn.id='empty-new-task';
    btn.textContent=uiText('console.firstSessionCta','＋ 新建第一个会话');
    btn.addEventListener('click',()=>openNewTask());
    box.append(document.createElement('br'),btn)
  }
  return box
}

function renderList(restoring=false,force=false){
  // A device switch can restore the filter directly from that device's snapshot.
  if(statusFilter!==persistedStatusFilter)persistStatusFilter();
  if(typeof renderDraftDock==='function')renderDraftDock();
  renderIntegratorDock();
  syncContentSearch();
  if(typeof syncTabBadgeTotal==='function')syncTabBadgeTotal();
  else if(typeof Tatai!=='undefined'&&Tatai.tabBadge)Tatai.tabBadge.syncFromTasks(tasks);
  if(rowTitleEditSessionId&&!tasks.some(t=>t.session_id===rowTitleEditSessionId)){
    rowTitleEditRequestId++;
    rowTitleEditSessionId=null;
    rowTitleEditDraft='';
    rowTitleEditError=''
  }
  if(!force&&isRowTitleEditMounted())return;
  syncRunningRecentFinished();
  const ordinary=ordinaryListTasks();
  maybeAutoSelectGroupMode(ordinary);
  const pendingIntegrators=pendingIntegratorTasks();
  const excludedArchivedAll=typeof serverExcludedArchivedCount==='function'?serverExcludedArchivedCount('all'):0;
  const excludedArchivedByHost=typeof serverExcludedArchivedCount==='function'?serverExcludedArchivedCount(hostFilter):0;
  const archivedLoadingNow=statusFilter==='archived'&&typeof isArchivedSessionsLoading==='function'&&isArchivedSessionsLoading();
  const hasListTasks=ordinary.length>0||pendingIntegrators.length>0||excludedArchivedAll>0;
  const tasksLoadingNow=!contentSearchLoading&&typeof initialTasksLoaded==='boolean'&&!initialTasksLoaded&&!hasListTasks;
  const recentKey=statusFilter==='running'?[...runningRecentFinished.keys()].sort().join(','):'';
  const contentSearchSignature=JSON.stringify([contentSearchLoading,ordinary.concat(pendingIntegrators).filter(task=>contentSearchHits.has(task.session_id)).map(task=>{
    const hit=contentSearchHits.get(task.session_id);
    return [task.session_id,hit.snippet,hit.match_count]
  })]);
  const expandSig=[...groupExpandOverrides.entries()].map(([k,v])=>k+'='+(v?1:0)).sort().join(',');
  const signature=(tasksLoadingNow?'loading#':'ready#')+listMode+'#'+groupQuickFilter+'#'+selectedGroupId+'#'+hostFilter+'#'+statusFilter+'#'+recentKey+'#'+taskSearchQuery+'#'+[...collapsedProjects].join(',')+'#'+[...collapsedGroups].join(',')+'#'+expandSig+'#'+ordinary.map(x=>[x.session_id,x.is_draft_creating?1:0,x.provider,x.project_name,x.project_root,x.title,x.custom_title||'',x.group_id||'',x.group_name||'',x.topic_key||'',x.topic_title||'',x.source_kind||'',x.summary_one_liner||'',x.source_url||'',x.cwd,x.status,hasActiveAsyncWatch(x),isRunningListTask(x),typeof taskWatchBadge==='function'?JSON.stringify(taskWatchBadge(x)):'',typeof taskDeployCallbackBadge==='function'?JSON.stringify(taskDeployCallbackBadge(x)):'',x.handoff_report_pending===true?(x.deploy_callback||x.worktree?.deploy_callback)?.batch_seq??true:false,x.status_pending,x.needs_approval,x.pending_approvals||0,x.permission_tier||'',x.permission_override||'',x.awaiting,x.pending_questions?.length,x.needs_input,x.standby_until||0,x.unread,x.unread_viewed?1:0,x.last_activity_at||x.updated_at||x.created_at,x.prompt_at,x.subagent_activity_at||0,x.last_turn_tokens,x.last_turn_duration_ms,x.last_error,x.board_archived,x.pinned?1:0,x.pinned_at||0,typeof worktreeRowSignature==='function'?worktreeRowSignature(x):'',typeof runningStaleSeconds==='function'?Math.floor(runningStaleSeconds(x,Date.now(),typeof latestServerMessageMs==='function'?latestServerMessageMs(x):0)/60):0,x.team?.enabled?(x.team.status+':'+(x.team.active_role_id||'')+':'+(x.team.roles?.length||0)+':'+(x.team.final_gate_state?.status||'')+':'+(x.team.checkpoint?.kind||'')):''].join(':')).join('|')+'@'+(ordinary.some(task=>task.session_id===selected)?selected:'')+'#'+(typeof draft==='undefined'?'':draft?.id||'')+'#'+showArchived+'#'+(rowTitleEditSessionId||'')+'#'+(typeof Tatai!=='undefined'&&Tatai.capabilities?Tatai.capabilities.get().pin:'')+'#'+excludedArchivedAll+':'+excludedArchivedByHost+':'+(archivedLoadingNow?1:0);
  const pendingSignature=JSON.stringify([pendingIntegrators.map(task=>[
    task.session_id,task.provider,task.project_name,task.project_root,taskGroupId(task),task.group_name,
    task.status,task.needs_approval,task.pending_approvals,task.awaiting,task.pending_questions?.length,
    task.needs_input,task.last_activity_at,typeof worktreeRowSignature==='function'?worktreeRowSignature(task):'',
  ]),pendingIntegrators.some(task=>task.session_id===selected)?selected:'']);
  const nextSignature=signature+'#'+contentSearchSignature+'#'+pendingSignature;
  if(!force&&nextSignature===listSignature)return;
  const listVisible=isListVisible();
  if(listVisible&&!restoring)saveListScroll();
  listSignature=nextSignature;
  activeSwipeWrap=null;
  if(tasksLoadingNow)clearSidebarFilterSlots();
  const tools=tasksLoadingNow?[]:listTools(hasListTasks);
  const rows=tasksLoadingNow||archivedLoadingNow?[]:listRows();
  restoringListScroll=true;
  try{
    list.replaceChildren(...(tasksLoadingNow?[loadingListNode()]:(hasListTasks?[...tools,...(archivedLoadingNow?[loadingListNode(uiText('sidebar.loadingArchived','正在加载已归档会话…'))]:(rows.length?rows:[emptyListNode(true)]))]:[emptyListNode(false)])));
    if(listVisible)list.scrollTop=savedListScrollTop
  }finally{restoringListScroll=false}
}
