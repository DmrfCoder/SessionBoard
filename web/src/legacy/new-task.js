// New task dialog: host, project and folder choice.

function renderHostChoice(){
  for(const button of document.querySelectorAll('#new-task-modal .host-choice button')){
    button.setAttribute('aria-pressed',String(button.dataset.host===newTaskHost));
    if(!button.querySelector('.host-icon'))button.prepend(hostIcon(button.dataset.host))
  }
  $('new-task-note').textContent=newTaskHost==='team'?'多 Agent 跨宿主协同模式：可自由组合 Antigravity（Carbon/Neon）、ChatGPT（GPT + Computer Use）与 Claude 角色，共享同一份工作区与上下文账本。':newTaskHost==='claude'?'看板新建的 Claude 会话运行于 Claude Code 命令行端，可在看板或终端继续；结构化提问与审批均会在看板展示。':newTaskHost==='antigravity'?(antigravityUsesCli()?'Antigravity 会话通过本机 agy CLI 直接启动并流式同步到看板，结构化提问也会在看板展示。':'Antigravity 会话通过官方 Sidecar (agentapi) 直接在桌面端创建原会话，沿用桌面端账号与订阅额度（可在设置中切换本机 Turbo CLI）。'):'Codex 会话通过本机 App Server 直接启动并同步到看板，可在对话草稿中自选初始模型与思考深度。'
  if(newTaskHost==='trae')$('new-task-note').textContent='请在 TRAE IDE 中打开工作区并新建会话。看板可查看已有的 TRAE Worktree。'
}

let newTaskProjectsRequest=0;
async function loadNewTaskProjects(){
  const projectSelect=$('project-select'),host=newTaskHost;
  const request=++newTaskProjectsRequest,epoch=worktreeEpoch();
  const stale=()=>request!==newTaskProjectsRequest||host!==newTaskHost||epoch!==worktreeEpoch()||$('new-task-modal').hidden;
  projectSelect.replaceChildren(new Option('正在读取项目…',''));
  renderNewTaskWorktree();
  $('create-new-task').disabled=true;
  $('new-task-error').textContent='';
  try{
    const response=await fetch('/api/projects'+(hookQueuedProvider(host)?'?host='+encodeURIComponent(host):''),{cache:'no-store'});
    const data=await readJson(response);
    if(stale())return;
    if(!response.ok)throw Error(data.error||'读取项目失败');
    const projects=data.projects||[];
    newTaskProjects=projects;
    projectSelect.replaceChildren(new Option('不选择项目（纯聊天）','__chat__'),...projects.map(project=>new Option(project.name||project.rootPath||project.projectId,project.projectId)),new Option('选择其他文件夹…','__folder__'));
    const preferred=newTaskRoot&&projects.find(project=>project.rootPath===newTaskRoot);
    if(preferred)projectSelect.value=preferred.projectId;else if(newTaskRoot)projectSelect.value='__folder__';else projectSelect.value=projects.length?projects[0].projectId:'__chat__';
    if(newTaskRoot&&!preferred){
      folderView=null;
      $('folder-picker').hidden=false;
      openFolder(newTaskRoot).then(ok=>{if(ok===false&&!stale())openFolder()});
      renderFolderTrust()
    }else projectSelect.dispatchEvent(new Event('change'));
    if(host==='claude'){
      renderHostChoice();
      const pending=(data.needsTrust||[]);
      if(pending.length)$('new-task-note').textContent+='\n未列出（需先在 Claude 里信任一次该文件夹）：'+pending.join('、');
    }
    $('create-new-task').disabled=host==='trae'
  }catch(e){
    if(stale())return;
    projectSelect.replaceChildren(new Option('无法读取项目',''));
    $('create-new-task').disabled=true;
    $('new-task-error').textContent=e.message
  }
}

function chosenFolder(){
  return $('project-select').value==='__folder__'&&folderView?{path:folderView.path,newFolder:$('folder-new-name').value.trim()}:null
}

function renderFolderTrust(){
  const folder=chosenFolder();
  const needs=newTaskHost==='claude'&&!!folder&&(!!folder.newFolder||!folderView.claudeTrusted);
  const trust=$('folder-trust');
  const trustPath=folder?JSON.stringify([newTaskHost,folder.path,folder.newFolder]):'';
  if(trust.dataset.path!==trustPath){
    trust.checked=false;
    trust.dataset.path=trustPath
  }
  $('folder-trust-wrap').hidden=!needs;
  $('folder-hint').textContent=!folder?'':'将在：'+folder.path+(folder.newFolder?'/'+folder.newFolder:'');
  renderNewTaskWorktree()
}

function renderNewTaskWorktree(){
  const id=$('project-select').value;
  const folder=chosenFolder();
  const cwd=folder?.path||newTaskProjects.find(project=>project.projectId===id)?.rootPath;
  newTaskWorktree=updateWorktreeChoice($('new-task-worktree'),newTaskWorktree,{
    cwd,host:newTaskHost,newFolder:!!folder?.newFolder
  })
}

async function openFolder(path){
  const request=++folderRequest,epoch=worktreeEpoch();
  folderView=null;
  renderFolderTrust();
  $('folder-list').replaceChildren(Object.assign(document.createElement('div'),{className:'folder-empty',textContent:'正在读取…'}));
  try{
    const response=await fetch('/api/folders'+(path?'?path='+encodeURIComponent(path):''),{cache:'no-store'});
    const data=await readJson(response);
    if(request!==folderRequest||epoch!==worktreeEpoch())return;
    if(!response.ok)throw Error(data.error||'读取文件夹失败');
    folderView=data;
    $('folder-current').textContent=data.path.replace(data.home,'~')||'~';
    $('folder-up').disabled=!data.parent;
    const items=data.folders.map(item=>{
      const b=document.createElement('button');
      b.type='button';
      b.className='folder-item';
      b.textContent='📁 '+item.name;
      b.addEventListener('click',()=>openFolder(item.path));
      return b
    });
    $('folder-list').replaceChildren(...(items.length?items:[Object.assign(document.createElement('div'),{className:'folder-empty',textContent:'这里没有子文件夹'})]));
    renderFolderTrust();
    return true
  }catch(e){
    if(request!==folderRequest||epoch!==worktreeEpoch())return;
    $('folder-list').replaceChildren(Object.assign(document.createElement('div'),{className:'folder-empty',textContent:e.message}));
    return false
  }
}

// A Claude or Antigravity session launched via CLI binds its conversation ID as soon as its stream/hook arrives.
async function awaitNewSession(data,stillCurrent=()=>true){
  if(!data.pending)return;
  const agy=data.hostId==='antigravity';
  if(!agy&&!data.threadId)return;
  const ready=()=>data.threadId&&(data.session||tasks.some(task=>task.session_id===data.threadId));
  const deadline=Date.now()+20000;
  for(let i=0;i<133&&!ready()&&Date.now()<deadline;i++){
    await new Promise(r=>setTimeout(r,150));
    if(!stillCurrent()||ready())return;
    if(agy&&data.launchId&&!data.threadId){
      try{
        const response=await fetch('/api/antigravity-launch/'+data.launchId,{cache:'no-store'});
        if(response.ok){
          const info=await readJson(response);
          if(info.threadId){
            data.threadId=info.threadId;
            if(info.session)data.session=info.session
          }
        }
      }catch(e){}
    }
    if(!stillCurrent()||ready())return;
    await refresh()
  }
  if(stillCurrent()&&!ready())throw Error(agy&&!antigravityUsesCli()?'Antigravity 桌面端会话启动超时，请确认已打开 Antigravity 桌面端并启用「'+antigravitySidecarTitle()+'」。':(agy?'Antigravity':'Claude')+' CLI 会话启动超时，请确认本机已登录对应命令行后再试。')
}

function openNewTask(preset={}){
  disposeWorktreeChoice(newTaskWorktree);
  newTaskWorktree=null;
  if(preset.host)newTaskHost=preset.host;
  newTaskRoot=preset.root||'';
  $('folder-new-name').value='';
  $('folder-trust').checked=false;
  $('new-task-modal').hidden=false;
  $('new-task-error').textContent='';
  renderHostChoice();
  loadNewTaskProjects()
}
