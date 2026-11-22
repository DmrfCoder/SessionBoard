// The task list: recent and project modes, archive, notices and scroll position.

const listModeKey='board-list-mode',collapsedProjectsKey='board-collapsed-projects';
let listMode='recent',collapsedProjects=new Set();

try{
  listMode=['recent','project'].includes(localStorage.getItem(listModeKey))?localStorage.getItem(listModeKey):'recent';
  collapsedProjects=new Set(JSON.parse(localStorage.getItem(collapsedProjectsKey)||'[]'))
}catch(e){}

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

function listRow(task){
  const row=taskRow(task);
  if(task.board_archived){
    row.classList.add('archived');
    const tag=document.createElement('span');
    tag.className='archived-tag';
    tag.textContent='已归档';
    row.querySelector('.task-bottom')?.append(tag)
  }
  const tag=row.querySelector('.task-id');
  if(tag)tag.replaceChildren(hostIcon(task.provider),document.createTextNode(task.session_id.slice(0,8)));
  if(task.unread){
    const read=document.createElement('button');
    read.type='button';
    read.className='mark-read';
    read.textContent='标为已读';
    read.title='不打开会话，直接标为已读';
    read.addEventListener('click',event=>{
      event.preventDefault();
      event.stopPropagation();
      read.disabled=true;
      markRead(task.session_id)
    });
    row.querySelector('.task-bottom').append(read)
  }
  const archive=document.createElement('button');
  archive.type='button';
  archive.className='row-archive';
  archive.textContent=task.board_archived?'取消归档':'归档';
  archive.title=task.board_archived?'放回会话列表':'只在看板里隐藏，不影响原会话；之后完成新一轮时会自动回到列表';
  archive.addEventListener('click',event=>{
    event.preventDefault();
    event.stopPropagation();
    setArchived(task.session_id,!task.board_archived,archive)
  });
  row.querySelector('.task-bottom').append(archive);
  const time=row.querySelector('.task-time');
  if(time&&promptTime(task))time.textContent=listTime(promptTime(task));
  return row
}

function listRows(){
  const shown=visibleTasks();
  for(const button of document.querySelectorAll('.list-mode button'))button.setAttribute('aria-pressed',String(button.dataset.mode===listMode));
  $('list-label').textContent={recent:'最近任务',project:'按项目'}[listMode];
  if(listMode!=='project')return [...shown].sort((a,b)=>promptTime(b)-promptTime(a)||a.session_id.localeCompare(b.session_id)).map(listRow);
  const groups=new Map();
  for(const task of shown){
    const name=task.project_name||'本地任务';
    if(!groups.has(name))groups.set(name,[]);
    groups.get(name).push(task)
  }
  // Fixed order while sessions run: projects by name, sessions newest-created first.
  const created=task=>task.created_at||activityTime(task),byName=new Intl.Collator('zh-CN',{numeric:true,sensitivity:'base'});
  const ordered=[...groups.entries()].map(([name,items])=>[name,items.sort((a,b)=>created(b)-created(a)||a.session_id.localeCompare(b.session_id))]).sort((a,b)=>byName.compare(a[0],b[0]));
  const nodes=[];
  for(const [name,items] of ordered){
    const collapsed=collapsedProjects.has(name)&&!items.some(task=>task.session_id===selected);
    const group=document.createElement('section');
    group.className='project-group'+(collapsed?' collapsed':'');
    const head=document.createElement('button');
    head.type='button';
    head.className='project-head';
    head.setAttribute('aria-expanded',String(!collapsed));
    head.title=collapsed?'展开项目':'折叠项目';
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
    count.textContent=items.length+' 个会话'+(running?' · '+running+' 执行中':'');
    head.append(chevron,folder,label);
    if(unread){
      const badge=document.createElement('span');
      badge.className='project-unread';
      badge.textContent=unread+' 未读';
      head.append(badge)
    }
    head.append(count);
    head.addEventListener('click',()=>toggleProject(name));
    const latest=items[0],root=items.find(task=>task.project_root)?.project_root||items.find(task=>task.cwd)?.cwd||'';
    const add=document.createElement('button');
    add.type='button';
    add.className='project-new';
    add.textContent='＋';
    add.title='在「'+name+'」里新建会话';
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
    archive.textContent=allArchived?'取消归档':'归档';
    archive.title=allArchived?'把这个项目的会话放回列表':'归档这个项目下的全部会话（只在看板里隐藏；之后完成新一轮的会话会自动回来）';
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
        row.querySelector('.task-title').textContent=task.title||'未命名任务';
        children.append(row)
      }
      group.append(children)
    }
    nodes.push(group);
  }
  return nodes;
}

const showArchivedKey='codex-session-board-show-archived';
let showArchived=false,hostFilter='all';

try{
  showArchived=localStorage.getItem(showArchivedKey)==='true'
}catch(e){}

function unarchivedPool(){
  return showArchived?tasks:tasks.filter(task=>!task.board_archived)
}

function visibleTasks(){
  const pool=unarchivedPool();
  return hostFilter==='all'?pool:pool.filter(task=>(task.provider||'codex')===hostFilter)
}

async function setArchived(id,archived,button){
  const task=tasks.find(x=>x.session_id===id);
  button.disabled=true;
  try{
    const response=await fetch('/api/sessions/'+id+'/archive',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({archived})});
    if(!response.ok)throw Error(response.status===403?'看板网关未放行归档，请更新网关':'HTTP '+response.status);
    if(task)task.board_archived=archived;
    listSignature='';
    renderList()
  }catch(e){
    button.disabled=false;
    showListNotice((archived?'归档':'恢复')+'失败：'+e.message)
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
  button.textContent=archived?'归档中…':'恢复中…';
  const results=await Promise.all(items.map(task=>fetch('/api/sessions/'+task.session_id+'/archive',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({archived})}).then(response=>{
    if(response.ok)task.board_archived=archived;
    return response.ok||response.status
  }).catch(()=>0)));
  listSignature='';
  renderList();
  const failed=results.filter(result=>result!==true);
  if(failed.length)showListNotice((archived?'归档':'恢复')+'失败：'+(failed.includes(403)?'看板网关未放行归档，请更新网关':failed.length+' 个会话没有处理成功，请稍后重试'))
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
    bar.setAttribute('aria-label','按应用筛选');
    for(const [key,label] of [['all','全部'],['codex','Codex'],['claude','Claude'],['antigravity','Antigravity'],['trae','TRAE']]){
      const count=key==='all'?pool.length:(byHost.get(key)||0);
      if(key!=='all'&&!count&&hostFilter!==key)continue;
      const b=document.createElement('button');
      b.type='button';
      b.className='host-filter';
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
  const unread=visibleTasks().filter(task=>task.unread);
  const tools=document.createElement('div');
  tools.className='list-tools';
  const archivedCount=tasks.filter(task=>task.board_archived).length;
  if(archivedCount||showArchived){
    const b=document.createElement('button');
    b.type='button';
    b.className='archive-toggle';
    b.setAttribute('aria-pressed',String(showArchived));
    b.textContent=showArchived?'隐藏已归档':'已归档（'+archivedCount+'）';
    b.addEventListener('click',()=>{
      showArchived=!showArchived;
      try{localStorage.setItem(showArchivedKey,String(showArchived))}catch(e){}
      listSignature='';
      renderList()
    });
    tools.append(b)
  }
  if(listMode==='project'){
    for(const [text,collapse] of [['全部折叠',true],['全部展开',false]]){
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
    b.textContent='全部标为已读（'+unread.length+'）';
    b.addEventListener('click',async()=>{
      b.disabled=true;
      await Promise.all(unread.map(task=>markRead(task.session_id)))
    });
    tools.append(b)
  }
  const notice=listNotice?[Object.assign(document.createElement('div'),{className:'list-notice',textContent:listNotice,role:'alert'})]:[];
  return [...hostNodes,...(tools.childElementCount?[tools]:[]),...notice];
}

function setAllProjects(collapse){
  collapsedProjects=collapse?new Set(tasks.map(task=>task.project_name||'本地任务')):new Set();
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

function renderList(restoring=false){
  const signature=listMode+'#'+hostFilter+'#'+[...collapsedProjects].join(',')+'#'+tasks.map(x=>[x.session_id,x.provider,x.project_name,x.title,x.status,x.status_pending,x.needs_approval,x.awaiting,x.standby_until||0,x.unread,x.last_activity_at,x.last_turn_tokens,x.last_turn_duration_ms,x.last_error,x.board_archived].join(':')).join('|')+'@'+selected+'#'+showArchived;
  if(signature===listSignature)return;
  const listVisible=isListVisible();
  if(listVisible&&!restoring)saveListScroll();
  listSignature=signature;
  const rows=listRows();
  restoringListScroll=true;
  try{
    list.replaceChildren(...(tasks.length?[...listTools(),...(rows.length?rows:[Object.assign(document.createElement('div'),{className:'sidebar-empty',textContent:'当前筛选下没有会话。'})])]:[Object.assign(document.createElement('div'),{className:'sidebar-empty',textContent:'还没有新任务。在已接入的 Codex、TRAE、Claude 或 Antigravity 对话中发送指令后，这里会自动出现。'})]));
    if(listVisible)list.scrollTop=savedListScrollTop
  }finally{restoringListScroll=false}
}
