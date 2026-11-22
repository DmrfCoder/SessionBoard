// The task list: search, multi-dimensional filters, pinning, explicit archived view, recent and project modes.

const listModeKey='board-list-mode',collapsedProjectsKey='board-collapsed-projects';
let listMode='recent',collapsedProjects=new Set();

try{
  listMode=['recent','project'].includes(localStorage.getItem(listModeKey))?localStorage.getItem(listModeKey):'recent';
  collapsedProjects=new Set(JSON.parse(localStorage.getItem(collapsedProjectsKey)||'[]'))
}catch(e){}

const PIN_ICON_SVG='<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M9.8 2.2 13.8 6.2 12.6 7.4 11.4 6.7 8.8 9.3 9.4 11.3 8.3 12.4 5.9 10 3 12.9 2.1 12 5 9.1 2.6 6.7 3.7 5.6 5.7 6.2 8.3 3.6 7.6 2.4z" fill="currentColor"/></svg>';

function setListMode(mode){
  listMode=mode;
  try{localStorage.setItem(listModeKey,mode)}catch(e){}
  listSignature='';
  renderList()
}

function toggleProject(name){
  collapsedProjects.has(name)?collapsedProjects.delete(name):collapsedProjects.add(name);
  try{
    localStorage.setItem(collapsedProjectsKey,JSON.stringify([...collapsedProjects]))
  }catch(e){}
  listSignature='';
  renderList()
}

const shortDate=new Intl.DateTimeFormat('zh-CN',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false});

function listTime(seconds){
  const when=new Date(seconds*1000),now=new Date();
  return when.toDateString()===now.toDateString()?dateTime.format(when):shortDate.format(when)
}

function isTaskPending(task){
  return !!(task?.needs_approval||Number(task?.pending_approvals)>0||task?.awaiting==='question'||(task?.status==='running'&&task?.needs_input))
}

function matchesTaskSearch(task,query){
  const q=String(query||'').trim().toLowerCase();
  if(!q)return true;
  const hay=[task?.title,task?.project_name,task?.cwd,task?.project_root,task?.session_id,task?.native_session_id].filter(Boolean).join('\n').toLowerCase();
  return q.split(/\s+/).every(term=>hay.includes(term))
}

function setTaskSearch(query){
  const next=String(query||'');
  if(next===taskSearchQuery)return;
  taskSearchQuery=next;
  const clearBtn=typeof $==='function'?$('task-search-clear'):null;
  if(clearBtn)clearBtn.hidden=!taskSearchQuery.trim();
  listSignature='';
  renderList()
}

function setStatusFilter(next){
  const valid=['all','running','pending','unread','archived'];
  const chosen=valid.includes(next)?next:'all';
  statusFilter=chosen;
  showArchived=chosen==='archived';
  listSignature='';
  renderList()
}

function listRow(task){
  const row=taskRow(task);
  if(task.pinned){
    row.classList.add('pinned');
    const pinMark=document.createElement('span');
    pinMark.className='pin-indicator';
    pinMark.title=uiText('sidebar.pinnedTag','已置顶');
    pinMark.setAttribute('aria-label',uiText('sidebar.pinnedTag','已置顶'));
    pinMark.innerHTML=PIN_ICON_SVG;
    const top=row.querySelector('.task-top');
    if(top&&typeof top.prepend==='function')top.prepend(pinMark)
  }
  if(task.board_archived){
    row.classList.add('archived');
    const tag=document.createElement('span');
    tag.className='archived-tag';
    tag.textContent=uiText('sidebar.archivedTag','已归档');
    row.querySelector('.task-bottom')?.append(tag)
  }
  const tag=row.querySelector('.task-id');
  if(tag)tag.replaceChildren(hostIcon(task.provider),document.createTextNode(task.session_id.slice(0,8)));
  const bottom=row.querySelector('.task-bottom');
  if(task.unread&&bottom){
    const read=document.createElement('button');
    read.type='button';
    read.className='mark-read';
    read.textContent=uiText('sidebar.markRead','标为已读');
    read.title=uiText('sidebar.markReadTitle','不打开会话，直接标为已读');
    read.addEventListener('click',event=>{
      event.preventDefault();
      event.stopPropagation();
      read.disabled=true;
      markRead(task.session_id)
    });
    bottom.append(read)
  }
  if(bottom){
    const pin=document.createElement('button');
    pin.type='button';
    pin.className='row-pin'+(task.pinned?' is-pinned':'');
    pin.setAttribute('aria-pressed',String(!!task.pinned));
    pin.title=task.pinned?uiText('sidebar.unpinTitle','取消置顶此会话'):uiText('sidebar.pinTitle','置顶此会话到列表顶部');
    pin.setAttribute('aria-label',task.pinned?uiText('sidebar.unpin','取消置顶'):uiText('sidebar.pin','置顶'));
    pin.innerHTML=PIN_ICON_SVG;
    pin.addEventListener('click',event=>{
      event.preventDefault();
      event.stopPropagation();
      setPinned(task.session_id,!task.pinned,pin)
    });
    bottom.append(pin);
    const archive=document.createElement('button');
    archive.type='button';
    archive.className='row-archive'+(task.board_archived?' row-restore':'');
    archive.textContent=task.board_archived?uiText('sidebar.unarchive','取消归档'):uiText('sidebar.archive','归档');
    archive.title=task.board_archived?uiText('sidebar.unarchiveTitle','放回会话列表'):uiText('sidebar.archiveTitle','只在看板里隐藏，不影响原会话；之后完成新一轮时会自动回到列表');
    archive.addEventListener('click',event=>{
      event.preventDefault();
      event.stopPropagation();
      setArchived(task.session_id,!task.board_archived,archive)
    });
    bottom.append(archive)
  }
  const time=row.querySelector('.task-time');
  if(time&&promptTime(task))time.textContent=listTime(promptTime(task));
  return row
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
  const shown=visibleTasks();
  for(const button of document.querySelectorAll('.list-mode button'))button.setAttribute('aria-pressed',String(button.dataset.mode===listMode));
  const labelEl=typeof $==='function'?$('list-label'):null;
  if(labelEl){
    labelEl.textContent=statusFilter==='archived'
      ?uiText('sidebar.archivedView','已归档会话')
      :{recent:uiText('sidebar.recentTasks','最近任务'),project:uiText('sidebar.byProject','按项目')}[listMode]
  }
  const pinned=sortPinnedTasks(shown.filter(task=>!!task.pinned));
  const regular=shown.filter(task=>!task.pinned);
  const nodes=[];
  if(pinned.length)nodes.push(pinnedSection(pinned));
  if(listMode!=='project'){
    const sorted=[...regular].sort((a,b)=>promptTime(b)-promptTime(a)||a.session_id.localeCompare(b.session_id));
    for(const task of sorted)nodes.push(listRow(task));
    return nodes
  }
  const groups=new Map();
  for(const task of regular){
    const name=task.project_name||uiText('sidebar.localTask','本地任务');
    if(!groups.has(name))groups.set(name,[]);
    groups.get(name).push(task)
  }
  // Fixed order while sessions run: projects by name, sessions newest-created first.
  const created=task=>task.created_at||activityTime(task),byName=new Intl.Collator('zh-CN',{numeric:true,sensitivity:'base'});
  const ordered=[...groups.entries()].map(([name,items])=>[name,items.sort((a,b)=>created(b)-created(a)||a.session_id.localeCompare(b.session_id))]).sort((a,b)=>byName.compare(a[0],b[0]));
  for(const [name,items] of ordered){
    const collapsed=collapsedProjects.has(name)&&!items.some(task=>task.session_id===selected)&&!taskSearchQuery.trim();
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
    const running=items.filter(task=>task.status==='running').length,unread=items.filter(task=>task.unread).length;
    count.textContent=uiText('sidebar.sessionCount','{count} 个会话',{count:items.length})+(running?uiText('sidebar.runningSuffix',' · {count} 执行中',{count:running}):'');
    head.append(chevron,folder,label);
    if(unread){
      const badge=document.createElement('span');
      badge.className='project-unread';
      badge.textContent=uiText('sidebar.unreadCount','{count} 未读',{count:unread});
      head.append(badge)
    }
    head.append(count);
    head.addEventListener('click',()=>toggleProject(name));
    const latest=items[0],root=items.find(task=>task.project_root)?.project_root||items.find(task=>task.cwd)?.cwd||'';
    const add=document.createElement('button');
    add.type='button';
    add.className='project-new';
    add.textContent='＋';
    add.title=uiText('sidebar.newInProject','在「{name}」里新建会话',{name});
    add.setAttribute('aria-label',add.title);
    add.addEventListener('click',event=>{
      event.stopPropagation();
      const preferredHost=['claude','antigravity'].includes(latest?.provider)?latest.provider:'codex';
      if(root)navigateToDraft({host:preferredHost,root,name});else openNewTask({host:preferredHost})
    });
    const archivable=items,allArchived=archivable.length>0&&archivable.every(task=>task.board_archived);
    const archive=document.createElement('button');
    archive.type='button';
    archive.className='project-archive';
    archive.textContent=allArchived?uiText('sidebar.unarchive','取消归档'):uiText('sidebar.archive','归档');
    archive.title=allArchived?uiText('sidebar.projectUnarchiveTitle','把这个项目的会话放回列表'):uiText('sidebar.projectArchiveTitle','归档这个项目下的全部会话（只在看板里隐藏；之后完成新一轮的会话会自动回来）');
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
        row.querySelector('.task-title').textContent=task.title||uiText('sidebar.untitledTask','未命名任务');
        children.append(row)
      }
      group.append(children)
    }
    nodes.push(group);
  }
  return nodes;
}

const showArchivedKey='codex-session-board-show-archived';
let showArchived=false,hostFilter='all',statusFilter='all',taskSearchQuery='';

function unarchivedPool(){
  return statusFilter==='archived'?tasks.filter(task=>!!task.board_archived):tasks.filter(task=>!task.board_archived)
}

function matchesStatusFilter(task){
  if(statusFilter==='all'||statusFilter==='archived')return true;
  if(statusFilter==='running')return task.status==='running';
  if(statusFilter==='pending')return isTaskPending(task);
  if(statusFilter==='unread')return !!task.unread;
  return true
}

function visibleTasks(){
  let pool=unarchivedPool();
  if(hostFilter!=='all')pool=pool.filter(task=>(task.provider||'codex')===hostFilter);
  pool=pool.filter(matchesStatusFilter);
  if(taskSearchQuery.trim())pool=pool.filter(task=>matchesTaskSearch(task,taskSearchQuery));
  return pool
}

async function setPinned(id,pinned,button){
  const task=tasks.find(x=>x.session_id===id);
  if(button)button.disabled=true;
  try{
    const response=await fetch('/api/sessions/'+id+'/pin',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({pinned})});
    if(!response.ok)throw Error(response.status===403?uiText('sidebar.pinGatewayDenied','看板网关未放行置顶，请更新网关'):'HTTP '+response.status);
    let data={};
    try{data=await readJson(response)}catch(e){}
    if(task){
      task.pinned=pinned;
      if(pinned)task.pinned_at=typeof data.pinned_at==='number'?data.pinned_at:Date.now()/1000;
      else delete task.pinned_at
    }
    listSignature='';
    renderList();
    if(typeof showTask==='function'&&selected===id)showTask()
  }catch(e){
    if(button)button.disabled=false;
    showListNotice(uiText(pinned?'sidebar.pinFailed':'sidebar.unpinFailed',(pinned?'置顶':'取消置顶')+'失败：{error}',{error:e.message}))
  }finally{
    if(button)button.disabled=false
  }
}

async function setArchived(id,archived,button){
  const task=tasks.find(x=>x.session_id===id);
  if(button)button.disabled=true;
  try{
    const response=await fetch('/api/sessions/'+id+'/archive',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({archived})});
    if(!response.ok)throw Error(response.status===403?uiText('sidebar.archiveGatewayDenied','看板网关未放行归档，请更新网关'):'HTTP '+response.status);
    if(task)task.board_archived=archived;
    listSignature='';
    renderList()
  }catch(e){
    if(button)button.disabled=false;
    showListNotice(uiText(archived?'sidebar.archiveFailed':'sidebar.unarchiveFailed',(archived?'归档':'恢复')+'失败：{error}',{error:e.message}))
  }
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
  button.disabled=true;
  button.textContent=archived?uiText('sidebar.archiving','归档中…'):uiText('sidebar.restoring','恢复中…');
  const results=await Promise.all(items.map(task=>fetch('/api/sessions/'+task.session_id+'/archive',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({archived})}).then(response=>{
    if(response.ok)task.board_archived=archived;
    return response.ok||response.status
  }).catch(()=>0)));
  listSignature='';
  renderList();
  const failed=results.filter(result=>result!==true);
  if(failed.length)showListNotice((archived?'归档':'恢复')+'失败：'+(failed.includes(403)?uiText('sidebar.archiveGatewayDenied','看板网关未放行归档，请更新网关'):failed.length+' 个会话没有处理成功，请稍后重试'))
}

function listTools(){
  const pool=unarchivedPool(),byHost=new Map();
  for(const t of pool){
    const p=t.provider||'codex';
    byHost.set(p,(byHost.get(p)||0)+1)
  }
  const hostNodes=[];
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
      b.append(document.createTextNode(label+' '+count));
      b.addEventListener('click',()=>{
        hostFilter=hostFilter===key&&key!=='all'?'all':key;
        listSignature='';
        renderList()
      });
      bar.append(b)
    }
    hostNodes.push(bar)
  }
  const activeByHost=tasks.filter(t=>!t.board_archived&&(hostFilter==='all'||(t.provider||'codex')===hostFilter));
  const archivedAll=tasks.filter(t=>!!t.board_archived&&(hostFilter==='all'||(t.provider||'codex')===hostFilter));
  const statusCounts={
    all:activeByHost.length,
    running:activeByHost.filter(t=>t.status==='running').length,
    pending:activeByHost.filter(isTaskPending).length,
    unread:activeByHost.filter(t=>!!t.unread).length,
    archived:archivedAll.length
  };
  const statusBar=document.createElement('div');
  statusBar.className='status-filters';
  statusBar.setAttribute('role','group');
  statusBar.setAttribute('aria-label',uiText('filters.statusAria','按状态筛选'));
  for(const [key,labelKey,fallback] of [
    ['all','filters.statusAll','全部'],
    ['running','filters.statusRunning','运行中'],
    ['pending','filters.statusPending','待处理'],
    ['unread','filters.statusUnread','未读'],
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
    b.addEventListener('click',()=>{
      setStatusFilter(statusFilter===key&&key!=='all'?'all':key)
    });
    statusBar.append(b)
  }
  const unread=visibleTasks().filter(task=>task.unread);
  const tools=document.createElement('div');
  tools.className='list-tools';
  if(listMode==='project'&&statusFilter!=='archived'){
    for(const [text,collapse] of [[uiText('sidebar.collapseAll','全部折叠'),true],[uiText('sidebar.expandAll','全部展开'),false]]){
      const b=document.createElement('button');
      b.type='button';
      b.textContent=text;
      b.addEventListener('click',()=>setAllProjects(collapse));
      tools.append(b)
    }
  }
  if(unread.length){
    const b=document.createElement('button');
    b.type='button';
    b.className='read-all';
    b.textContent=uiText('sidebar.markAllRead','全部标为已读（{count}）',{count:unread.length});
    b.addEventListener('click',async()=>{
      b.disabled=true;
      await Promise.all(unread.map(task=>markRead(task.session_id)))
    });
    tools.append(b)
  }
  const archivedBanner=statusFilter==='archived'?[Object.assign(document.createElement('div'),{className:'archived-banner',textContent:uiText('sidebar.archivedHint','已归档会话仅在看板隐藏，点击「取消归档」可立即放回列表')})]:[];
  const notice=listNotice?[Object.assign(document.createElement('div'),{className:'list-notice',textContent:listNotice,role:'alert'})]:[];
  return [...hostNodes,statusBar,...archivedBanner,...(tools.childElementCount?[tools]:[]),...notice];
}

function setAllProjects(collapse){
  collapsedProjects=collapse?new Set(tasks.map(task=>task.project_name||uiText('sidebar.localTask','本地任务'))):new Set();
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
  return list.childElementCount>0&&!list.firstElementChild?.classList?.contains('sidebar-empty')
}

function saveListScroll(){
  if(isListVisible()&&hasListRows()&&!(listScrollFrame&&list.scrollTop===0&&savedListScrollTop>0))savedListScrollTop=list.scrollTop
}

function emptyListText(){
  if(!tasks.length)return uiText('sidebar.emptyAll','还没有新任务。在已接入的 Codex、TRAE、Claude 或 Antigravity 对话中发送指令后，这里会自动出现。');
  if(taskSearchQuery.trim())return uiText('sidebar.emptySearch','没有找到匹配「{query}」的会话。',{query:taskSearchQuery.trim()});
  if(statusFilter==='archived')return uiText('sidebar.emptyArchived','还没有已归档的会话。');
  return uiText('sidebar.emptyFiltered','当前筛选下没有会话。')
}

function emptyListNode(){
  const box=document.createElement('div');
  box.className='sidebar-empty';
  box.append(document.createTextNode(emptyListText()));
  if(!tasks.length&&typeof openNewTask==='function'){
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

function renderList(restoring=false){
  const signature=listMode+'#'+hostFilter+'#'+statusFilter+'#'+taskSearchQuery+'#'+[...collapsedProjects].join(',')+'#'+tasks.map(x=>[x.session_id,x.provider,x.project_name,x.title,x.cwd,x.status,x.status_pending,x.needs_approval,x.pending_approvals||0,x.permission_tier||'',x.permission_override||'',x.awaiting,x.needs_input,x.standby_until||0,x.unread,x.last_activity_at,x.last_turn_tokens,x.last_turn_duration_ms,x.last_error,x.board_archived,x.pinned?1:0,x.pinned_at||0].join(':')).join('|')+'@'+selected+'#'+showArchived;
  if(signature===listSignature)return;
  const listVisible=isListVisible();
  if(listVisible&&!restoring)saveListScroll();
  listSignature=signature;
  const rows=listRows();
  restoringListScroll=true;
  try{
    list.replaceChildren(...(tasks.length?[...listTools(),...(rows.length?rows:[emptyListNode()])]:[emptyListNode()]));
    if(listVisible)list.scrollTop=savedListScrollTop
  }finally{restoringListScroll=false}
}
