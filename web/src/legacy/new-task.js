// New task dialog: host, project and folder choice.

function renderHostChoice(){
  for(const button of document.querySelectorAll('#new-task-modal .host-choice button')){
    button.setAttribute('aria-pressed',String(button.dataset.host===newTaskHost));
    if(!button.querySelector('.host-icon'))button.prepend(hostIcon(button.dataset.host))
  }
  $('new-task-note').textContent=newTaskHost==='team'?'多 Agent 跨宿主协同模式：可自由组合 Antigravity（Carbon/Neon）、ChatGPT（GPT + Computer Use）与 Claude 角色，共享同一份工作区与上下文账本。':newTaskHost==='claude'?'看板新建的 Claude 会话运行于 Claude Code 命令行端，可在看板或终端继续；结构化提问与审批均会在看板展示。':newTaskHost==='antigravity'?(antigravityUsesCli()?'Antigravity 会话通过本机 agy CLI 直接启动并流式同步到看板，结构化提问也会在看板展示。':'Antigravity 会话通过官方 Sidecar (agentapi) 直接在桌面端创建原会话，沿用桌面端账号与订阅额度（可在设置中切换本机 Turbo CLI）。'):'Codex 会话通过本机 App Server 直接启动并同步到看板，可在对话草稿中自选初始模型与思考深度。'
  if(newTaskHost==='trae')$('new-task-note').textContent='请在 TRAE IDE 中打开工作区并新建会话。看板可查看已有的 TRAE Worktree。'
}

const newTaskProjectCache=new Map();
let newTaskProjectsRequest=null,newTaskFolderRequest=null;
let newTaskTopicMeta=null;

function renderNewTaskProjects(data,{initial=false,stale,context}){
  const select=$('project-select'),previous=select.value,root=newTaskRoot;
  const projects=Array.isArray(data?.projects)?data.projects:[];
  const preferred=root&&projects.find(project=>project.rootPath===root);
  const keepCurrent=!initial&&(previous==='__chat__'||previous==='__folder__'||projects.some(project=>project.projectId===previous));
  const promotePreset=!initial&&preferred&&previous==='__folder__'&&
    folderView?.path===root&&!$('folder-new-name').value&&!context.userChanged;
  newTaskProjects=projects;
  select.replaceChildren(new Option('不选择项目（纯聊天）','__chat__'),...projects.map(project=>new Option(project.name||project.rootPath||project.projectId,project.projectId)),new Option('选择其他文件夹…','__folder__'));
  select.value=keepCurrent&&!promotePreset?previous:(preferred?.projectId||(root?'__folder__':projects[0]?.projectId||'__chat__'));
  if(initial&&select.value==='__folder__'&&root&&!preferred){
    $('folder-picker').hidden=false;
    void openFolder(root).then(ok=>{if(ok===false&&!stale()&&select.value==='__folder__'&&!context.userChanged)void openFolder()})
  }else if(initial||select.value!==previous){
    select.dispatchEvent(new Event('change'))
  }
  if(newTaskHost==='claude'){
    renderHostChoice();
    const pending=data?.needsTrust||[];
    if(pending.length)$('new-task-note').textContent+='\n未列出（需先在 Claude 里信任一次该文件夹）：'+pending.join('、');
  }
}

async function loadNewTaskProjects(){
  const host=newTaskHost,epoch=worktreeEpoch();
  newTaskProjectsRequest?.controller.abort();
  if(newTaskProjectsRequest?.epoch!==epoch)newTaskProjectCache.clear();
  const context={controller:new AbortController(),epoch,userChanged:false};
  newTaskProjectsRequest=context;
  const stale=()=>newTaskProjectsRequest!==context||host!==newTaskHost||epoch!==worktreeEpoch()||$('new-task-modal').hidden;
  const select=$('project-select');
  const onChange=event=>{if(event.isTrusted)context.userChanged=true};
  select.addEventListener?.('change',onChange);
  const key=JSON.stringify([epoch,host]);
  const cached=newTaskProjectCache.get(key);
  $('create-new-task').disabled=host==='trae';
  $('new-task-error').textContent='';
  renderNewTaskProjects(cached,{initial:true,stale,context});
  try{
    const data=await fetchBoardJson('/api/projects'+(hookQueuedProvider(host)?'?host='+encodeURIComponent(host):''),{signal:context.controller.signal});
    if(stale())return;
    newTaskProjectCache.set(key,data);
    renderNewTaskProjects(data,{stale,context})
  }catch(e){
    if(stale()||context.controller.signal.aborted||cached)return;
    $('new-task-error').textContent='读取项目失败，可继续使用纯聊天或选择文件夹'
  }finally{
    select.removeEventListener?.('change',onChange)
  }
}

function chosenFolder(){
  return $('project-select').value==='__folder__'&&folderView?{path:folderView.path,newFolder:$('folder-new-name').value.trim()}:null
}

function renderFolderTrust(){
  const folder=chosenFolder();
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
  newTaskFolderRequest?.abort();
  const controller=new AbortController();
  newTaskFolderRequest=controller;
  const stale=()=>request!==folderRequest||epoch!==worktreeEpoch()||$('new-task-modal').hidden||$('project-select').value!=='__folder__';
  folderView=null;
  renderFolderTrust();
  $('folder-list').replaceChildren(Object.assign(document.createElement('div'),{className:'folder-empty',textContent:'正在读取…'}));
  try{
    const data=await fetchBoardJson('/api/folders'+(path?'?path='+encodeURIComponent(path):''),{signal:controller.signal});
    if(stale())return;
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
    if(stale()||controller.signal.aborted)return;
    $('folder-list').replaceChildren(Object.assign(document.createElement('div'),{className:'folder-empty',textContent:e.message}));
    return false
  }
}

// A Claude or Antigravity session launched via CLI binds its conversation ID as soon as its stream/hook arrives.
async function awaitNewSession(data,stillCurrent=()=>true,onProgress=()=>{}){
  if(!data.pending)return;
  const agy=data.hostId==='antigravity';
  if(!agy&&!data.threadId)return;
  const ready=()=>data.threadId&&(data.session||tasks.some(task=>task.session_id===data.threadId));
  const deadline=Date.now()+20000;
  onProgress(agy&&!data.threadId?'正在等待 Antigravity 创建会话…':'会话已启动，正在同步…');
  for(let i=0;i<133&&!ready()&&Date.now()<deadline;i++){
    await new Promise(r=>setTimeout(r,150));
    if(!stillCurrent()||ready())return;
    if(agy&&data.launchId&&!data.threadId){
      try{
        const info=await fetchBoardJson('/api/antigravity-launch/'+data.launchId,{},Math.max(1,deadline-Date.now()));
        if(!stillCurrent())return;
        if(info.threadId){
          data.threadId=info.threadId;
          if(info.session)data.session=info.session;
          onProgress('会话已启动，正在同步…')
        }
      }catch(e){}
    }
    if(!stillCurrent()||ready())return;
    const pending=refresh();
    if(typeof waitForMessageSource==='function')await waitForMessageSource(pending,null,Math.max(1,deadline-Date.now()));
    else await pending
  }
  if(stillCurrent()&&!ready())throw Error(agy&&!antigravityUsesCli()?'Antigravity 桌面端会话启动超时，请确认已打开 Antigravity 桌面端并启用「'+antigravitySidecarTitle()+'」。':(agy?'Antigravity':'Claude')+' CLI 会话启动超时，请确认本机已登录对应命令行后再试。')
}

function openNewTask(preset={}){
  disposeWorktreeChoice(newTaskWorktree);
  newTaskWorktree=null;
  newTaskHost=preset.host||'team';
  newTaskRoot=preset.root||'';
  newTaskTopicMeta=preset.topicMeta&&typeof preset.topicMeta==='object'?{...preset.topicMeta}:null;
  folderView=null;
  newTaskFolderRequest?.abort();
  $('folder-new-name').value='';
  $('new-task-modal').hidden=false;
  $('new-task-error').textContent='';
  renderHostChoice();
  if(newTaskTopicMeta?.group_name){
    $('new-task-note').textContent='将在群「'+newTaskTopicMeta.group_name+'」下新建话题会话。'+($('new-task-note').textContent?' '+$('new-task-note').textContent:'')
  }
  loadNewTaskProjects()
}
