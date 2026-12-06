// Drafts: a new session whose composer sends the first message.

const pendingNewSessions=new Map();
const NEW_SESSION_CONFIRM_MS=30000;

function pendingNewSessionScope(){
  return typeof activeComputerScope==='function'?activeComputerScope():''
}

function pendingNewSessionEpoch(){
  return typeof currentComputerEpoch==='function'?currentComputerEpoch():''
}

function samePendingNewSessionEpoch(epoch){
  return typeof isCurrentComputerEpoch==='function'?isCurrentComputerEpoch(epoch):epoch===pendingNewSessionEpoch()
}

function applyPendingNewSessions(serverList,{scope=pendingNewSessionScope(),authoritative=true}={}){
  const sessions=(Array.isArray(serverList)?serverList:[]).filter(task=>task&&!task.is_draft_creating);
  const ids=new Set(sessions.map(task=>task.session_id));
  const pending=[];
  for(const [draftId,entry] of pendingNewSessions){
    if(entry.threadId&&Date.now()-entry.promotedAt>=NEW_SESSION_CONFIRM_MS){
      pendingNewSessions.delete(draftId);
      continue
    }
    if(entry.scope!==scope)continue;
    if(ids.has(entry.task.session_id)){
      if(authoritative)pendingNewSessions.delete(draftId);
      continue
    }
    if(entry.threadId||(samePendingNewSessionEpoch(entry.epoch)&&entry.draftRef?.sending))pending.push(entry.task)
  }
  return [...pending.reverse(),...sessions]
}

function renderPendingNewSessions(){
  const total=$('total'),running=$('running');
  if(total)total.textContent=tasks.length;
  if(running)running.textContent=tasks.filter(task=>task.status==='running'||task.status==='launching'||task.is_draft_creating).length;
  if(typeof syncActiveComputerMetrics==='function')syncActiveComputerMetrics();
  if(typeof renderList==='function')renderList(false,true)
}

function registerPendingDraftSession(d,text,photos){
  const createdAt=Date.now(),nowSec=createdAt/1000;
  const roles=d.team?.roles||[];
  const title=(text||(photos.length?'查看图片':'未命名任务')).slice(0,120);
  const cwd=d.root==='__chat__'?'':(d.root||'');
  const task={
    session_id:'draft:'+d.id,draft_id:d.id,is_draft_creating:true,
    provider:d.host==='team'?(roles.find(role=>role.id===d.team?.coordinator_role)||roles[0])?.host||'codex':d.host||'codex',
    project_name:d.name||(cwd?cwd.split('/').filter(Boolean).pop():'')||'本地任务',cwd,
    title,auto_title:title,status:'running',status_pending:false,
    created_at:nowSec,updated_at:nowSec,last_activity_at:nowSec,prompt_at:nowSec,turn_started_at:nowSec,
    unread:false,board_archived:false,pinned:false,
  };
  if(d.host==='team')task.team={enabled:true,status:'running',roles,...(d.team?.name?{name:d.team.name}:{})};
  pendingNewSessions.set(d.id,{task,draftRef:d,scope:pendingNewSessionScope(),epoch:pendingNewSessionEpoch(),createdAt});
  tasks=applyPendingNewSessions(tasks,{authoritative:false});
  if(typeof markTasksOwnedByActiveComputer==='function')markTasksOwnedByActiveComputer();
  renderPendingNewSessions()
}

function removePendingDraftSession(draftId){
  const entry=pendingNewSessions.get(draftId);
  if(!entry||entry.threadId)return;
  pendingNewSessions.delete(draftId);
  if(entry.scope!==pendingNewSessionScope()||!samePendingNewSessionEpoch(entry.epoch))return;
  tasks=applyPendingNewSessions(tasks,{authoritative:false});
  renderPendingNewSessions()
}

function promotePendingDraftSession(draftId,threadId,serverSession,extra){
  const entry=pendingNewSessions.get(draftId);
  if(!entry||entry.scope!==pendingNewSessionScope()||!samePendingNewSessionEpoch(entry.epoch))return;
  const {draft_id,is_draft_creating,...fallback}=entry.task;
  const existing=tasks.find(task=>task.session_id===threadId);
  const summary=serverSession||existing||{
    ...fallback,
    ...(extra?.team?{team:extra.team}:{}),
    ...(extra?.worktree_wait?{worktree_wait:extra.worktree_wait,...(extra.worktree_wait.status==='waiting'?{status:'waiting_main'}:{})}:{}),
  };
  const task={...summary,session_id:threadId,is_draft_creating:false};
  pendingNewSessions.set(draftId,{task,scope:entry.scope,epoch:entry.epoch,threadId,promotedAt:Date.now()});
  tasks=applyPendingNewSessions(tasks.filter(task=>task.session_id!==threadId),{authoritative:false});
  if(typeof boardSnapshotCache!=='undefined'&&boardSnapshotCache?.save){
    const confirmed=tasks.filter(task=>!task.is_draft_creating);
    const snapshot=typeof archiveSnapshotTasks==='function'?archiveSnapshotTasks(confirmed,entry.scope):confirmed;
    boardSnapshotCache.save(entry.scope,{tasks:snapshot,selected})
  }
  renderPendingNewSessions()
}

function newDraftId(){
  return crypto.randomUUID?crypto.randomUUID():'10000000-1000-4000-8000-100000000000'.replace(/[018]/g,c=>(c^crypto.getRandomValues(new Uint8Array(1))[0]&15>>c/4).toString(16))
}

function startDraft(preset,pendingDraft=null){
  if(!pendingDraft||draft!==pendingDraft){
    saveListScroll();
    select(null);
    draft=pendingDraft||{host:['claude','antigravity','team','trae'].includes(preset.host)?preset.host:'codex',root:preset.root||'',name:preset.name||'',target:preset.target||null,id:newDraftId(),sending:false,error:'',trusted:null,trust:!!preset.target?.trustFolder,model:'',effort:'',team:null,teamCustomized:false,worktree:preset.worktree||null};
    $('prompt').value=pendingDraft?'':promptDrafts.load('new:'+draft.root);
    if(!pendingDraft&&typeof switchPendingPhotos==='function')switchPendingPhotos(null,'new:'+(draft.root||''));
    if(!pendingDraft&&draft.host==='team'&&typeof loadTeamCatalog==='function'){ensureDraftTeamConfig(draft);loadTeamCatalog(true)}
  }
  document.body.classList.add('drafting');
  $('shell').classList.add('mobile-detail');
  renderDraftIntro();
  showTask();
  schedulePromptResize();
  if(pendingDraft){if(typeof renderList==='function')renderList()}
  else $('prompt').focus()
}

function endDraft(){
  if(!draft)return;
  if(typeof disposeWorktreeChoice==='function')disposeWorktreeChoice(draft.worktree);
  for(const id of ['model-select','effort-select'])delete $(id).dataset.draft;
  settingsSignature='';
  $('settings-panel').hidden=true;
  if($('settings-backdrop'))$('settings-backdrop').hidden=true;
  document.body.classList.remove('draft-claude');
  promptDrafts.save('new:'+draft.root,draft.creatingItem?.text??$('prompt').value);
  if(draft.creatingItem)pendingPhotos=draft.creatingItem.photos;
  if(typeof photoDrafts!=='undefined'&&photoDrafts)photoDrafts.stash('new:'+(draft.root||''),pendingPhotos);
  draft=null;
  document.body.classList.remove('drafting')
}

function renderDraftIntro(){
  if(draft.creatingItem){
    messages.className='conversation-inner';
    messages.replaceChildren(optimisticNode(draft.creatingItem));
    conversationScroller.afterRender();
    return
  }
  const box=document.createElement('div');
  box.className=draft.host==='team'?'draft-intro draft-intro-team':'draft-intro';
  const title=document.createElement('strong');
  title.textContent='在「'+draft.name+'」里新建会话';
  const path=document.createElement('div');
  path.className='draft-path';
  path.textContent=draft.root;
  const hosts=document.createElement('div');
  hosts.className='host-choice draft-hosts';
  hosts.setAttribute('role','group');
  hosts.setAttribute('aria-label','在哪个应用里新建');
  for(const [host,label] of [['codex','ChatGPT'],['claude','Claude'],['antigravity','Antigravity'],['team','多 Agent 协同'],['trae','TRAE']]){
    const b=document.createElement('button');
    b.type='button';
    b.dataset.host=host;
    b.setAttribute('aria-pressed',String(draft.host===host));
    b.append(hostIcon(host),document.createTextNode(label));
    b.addEventListener('click',()=>{
      if(!draft||draft.sending||draft.checkingWorktree||draft.host===host)return;
      draft.host=host;
      draft.model='';
      draft.effort='';
      if(host==='team'&&typeof ensureDraftTeamConfig==='function'){draft.team=null;draft.teamCustomized=false;ensureDraftTeamConfig(draft);loadTeamCatalog(true)}
      for(const id of ['model-select','effort-select'])delete $(id).dataset.draft;
      if(draft.target?.projectId)draft.target=null;
      if(draft.root==='__chat__')draft.target={chat:true};
      renderDraftIntro();
      renderDraftComposer()
    });
    hosts.append(b)
  }
  const options=document.createElement('div');
  options.className='draft-options';
  if(typeof updateWorktreeChoice==='function'){
    const container=worktreeNode('div','','worktree-create');
    draft.worktree=updateWorktreeChoice(container,draft.worktree,{
      cwd:draft.target?.newFolder?draft.target.folderPath:draft.root,host:draft.host,
      team:draft.host==='team'&&typeof ensureDraftTeamConfig==='function'?ensureDraftTeamConfig(draft):null,
      newFolder:!!draft.target?.newFolder
    });
    options.append(container)
  }
  if(draft.host==='team'&&typeof buildCompactTeamEditor==='function'){
    const tcfg=ensureDraftTeamConfig(draft);
    options.append(buildCompactTeamEditor(tcfg,()=>{if(draft)draft.teamCustomized=true;renderDraftIntro();renderDraftComposer()}));
    if(teamUsesClaude(tcfg)){
      const d=draft;
      if(d.trusted===false&&!d.target?.trustFolder){
        const trust=document.createElement('label');
        trust.className='draft-trust';
        const cb=document.createElement('input');
        cb.type='checkbox';
        cb.checked=d.trust;
        cb.addEventListener('change',()=>{
          d.trust=cb.checked;
          if(cb.checked&&d.error){d.error='';renderDraftComposer()}
        });
        trust.append(cb,document.createTextNode('当前编队含 Claude 角色：我信任这个文件夹以便 Claude 读取与执行'));
        options.append(trust)
      }
      if(d.trusted===null)checkDraftTrust(d)
    }
  }
  if(draft.host==='claude'){
    const d=draft;
    if(d.trusted===false&&!d.target?.trustFolder){
      const trust=document.createElement('label');
      trust.className='draft-trust';
      const box=document.createElement('input');
      box.type='checkbox';
      box.checked=d.trust;
      box.addEventListener('change',()=>{
        d.trust=box.checked;
        if(box.checked&&d.error){d.error='';renderDraftComposer()}
      });
      trust.append(box,document.createTextNode('我信任这个文件夹：Claude 将能读取、编辑并执行其中的文件'));
      options.append(trust)
    }
    if(d.trusted===null)checkDraftTrust(d)
  }
  const note=document.createElement('p');
  note.className='draft-note';
  note.textContent=draft.host==='team'?'选定上方协同编队并在下方输入任务目标，各专职角色将通过中央上下文账本与同一本地工作区自动接力完成（左侧列表仅占一条）。':draft.host==='claude'?'看板新建的 Claude 会话运行于 Claude Code 命令行端，可在看板或终端继续。在下方输入第一条消息，可以添加或直接粘贴图片。':draft.host==='antigravity'&&!antigravityUsesCli()?'在下方输入第一条消息，可以添加或直接粘贴图片，发送后通过官方 Sidecar (agentapi) 直接在 Antigravity 桌面端创建原会话并开始执行（可在右上角选择初始模型）。':'在下方输入第一条消息，可以添加或直接粘贴图片，发送后将按当前端权限档位通过本机 CLI 创建会话并开始执行。';
  if(draft.host==='trae')note.textContent='请在 TRAE IDE 中打开工作区并新建会话。看板可查看已有的 TRAE Worktree。';
  box.append(title,path,hosts,options,note);
  const permHint=typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.getDraftPermissionHint==='function'?Tatai.approvals.getDraftPermissionHint(draft,{antigravityUsesCli:antigravityUsesCli()}):'';
  if(permHint){
    const permBox=document.createElement('div');
    const perms=Tatai.approvals.getPermissions?.();
    const ep=draft.host==='claude'?'claude_cli':draft.host==='antigravity'?(antigravityUsesCli()?'antigravity_cli':'antigravity_app'):'codex_cli';
    const epTier=perms?.endpoints?.[ep]?.tier||perms?.tiers?.[ep]||'';
    permBox.className='draft-permission-note'+(epTier==='turbo'?' tier-turbo':'');
    permBox.textContent=permHint;
    box.append(permBox)
  }
  messages.className='detail-empty';
  messages.replaceChildren(box)
}

async function checkDraftTrust(d){
  try{
    if(d.target?.chat){d.trusted=true;return}
    const response=await fetch('/api/folders?path='+encodeURIComponent(d.target?.folderPath||d.root),{cache:'no-store'});
    const data=await readJson(response);
    d.trusted=response.ok&&!d.target?.newFolder?data.claudeTrusted===true:!d.target?.newFolder
  }catch(e){d.trusted=true}
  if(draft===d)renderDraftIntro()
}

async function draftTarget(d){
  if(d.root&&(d.host==='antigravity'||d.host==='claude'||d.host==='team')){
    return {folderPath:d.root}
  }
  try{
    const response=await fetch('/api/projects'+(hookQueuedProvider(d.host)?'?host='+encodeURIComponent(d.host):''),{cache:'no-store'});
    const data=await readJson(response);
    if(!response.ok){
      if(d.root)return {folderPath:d.root};
      throw Error(data.error||'读取项目失败')
    }
    const project=(data.projects||[]).find(item=>item.rootPath===d.root);
    return project?{projectId:project.projectId}:{folderPath:d.root}
  }catch(err){
    if(d.root)return {folderPath:d.root};
    throw err
  }
}

async function createDraftThread(d,body,launch,stillCurrent){
  async function send(options){
    const response=await fetch('/api/threads',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({...body,...options})});
    const data=await readJson(response);
    if(!response.ok)throw Object.assign(Error(data.error||'创建失败'),{status:response.status,data});
    return data
  }
  try{
    return await send(launch)
  }catch(error){
    if(error.status!==409||!stillCurrent()||!d.worktree)throw error;
    const code=worktreeErrorCode(error);
    if(code==='claude_worktree_trust_required'){
      d.worktree.trust=false;
      d.worktree.needsTrust=d.worktree.requiresTrust=true;
      throw Error('请先授权 Claude 信任本次创建的隔离目录')
    }
    if(code!=='worktree_disk_confirm_required'||!error.data.preflight)throw error;
    launch=await worktreeLaunchChoice(d.worktree,error.data.preflight);
    return launch&&stillCurrent()?send(launch):null
  }
}

async function sendDraft(){
  const d=draft;
  if(!d||d.host==='trae'||d.sending||d.checkingWorktree)return;
  const originalText=$('prompt').value,text=originalText.trim();
  if(!text&&!pendingPhotos.length)return;
  const launchEpoch=pendingNewSessionEpoch(),launchScope=pendingNewSessionScope();
  const stillCurrent=()=>samePendingNewSessionEpoch(launchEpoch)&&launchScope===pendingNewSessionScope();
  const item={requestId:d.id,text,photos:pendingPhotos,imageIds:[],state:'creating',baselineCount:0,baselineMatches:0,createdAt:Date.now()/1000};
  d.creatingItem=item;
  d.sending=true;
  d.error='';
  registerPendingDraftSession(d,text,item.photos);
  $('prompt').value='';
  pendingPhotos=[];
  $('photo-input').value='';
  renderPendingPhotos();
  schedulePromptResize();
  conversationScroller.latest();
  renderDraftIntro();
  renderDraftComposer();
  try{
    const launch=d.worktree?.cwd&&typeof worktreeLaunchChoice==='function'?await worktreeLaunchChoice(d.worktree):{};
    if(!stillCurrent())return;
    if(!launch)throw Error('');
    const {photos,imageIds}=item;
    const activeCompId=(typeof Tatai!=='undefined'&&typeof Tatai.computers?.activeId==='function')?(Tatai.computers.activeId()||''):'';
    const uploadTarget={targetKey:'draft:'+d.id,compId:activeCompId};
    if(typeof uploadPhotosConcurrently==='function'){
      await uploadPhotosConcurrently(photos,imageIds,photo=>Tatai.net.upload('/api/drafts/'+d.id+'/uploads',photo.file,photo.type),4,uploadTarget)
    }else{
      for(const photo of photos){
        const uploaded=await Tatai.net.upload('/api/drafts/'+d.id+'/uploads',photo.file,photo.type);
        const result=await readJson(uploaded);
        if(!uploaded.ok)throw Error(result.error||'图片上传失败');
        imageIds.push(result.image_id)
      }
    }
    if(!stillCurrent())return;
    if(launch.worktree_mode!=='worktree'&&(d.host==='claude'||(d.host==='team'&&typeof teamUsesClaude==='function'&&teamUsesClaude(d.team)))&&d.trusted===false&&!d.trust&&!d.target?.trustFolder)throw Error('Claude 还没信任过这个文件夹，请先勾选上方的“我信任这个文件夹”');
    const target={...(d.target||await draftTarget(d))};
    if((d.host==='claude'||(d.host==='team'&&typeof teamUsesClaude==='function'&&teamUsesClaude(d.team)))&&target.folderPath&&d.trust)target.trustFolder=true;
    const body={...target,prompt:text,host:d.host,draftId:d.id,image_ids:imageIds};
    if(d.host==='team'&&d.team)body.team=d.team;
    if(d.host==='codex'||d.host==='claude'||(d.host==='antigravity'&&antigravityUsesCli())){
      if(d.model)body.model=d.model;
      if(d.effort)body.effort=d.effort
    }else if(d.host==='antigravity'){
      if(d.model)body.model=d.model
    }
    if(!stillCurrent())return;
    const data=await createDraftThread(d,body,launch,()=>draft===d&&stillCurrent());
    if(!stillCurrent())return;
    if(!data)throw Error('');
    if(data.worktree_wait?.status==='waiting'||data.queued===true)data.threadId=data.threadId||data.session_id;
    else await awaitNewSession(data,stillCurrent);
    if(!stillCurrent())return;
    if(!data.threadId||!idPattern.test(data.threadId))throw Error('创建会话未返回有效会话 ID');
    if(imageIds.length){
      const draftBlobs=[];
      for(let i=0;i<photos.length;i++){
        const p=photos[i];
        const blob=p?._uploadedBlob||p?.file||null;
        if(blob){
          draftBlobs.push(blob);
          if(i<imageIds.length&&typeof seedLocalUploadedImage==='function'&&typeof sessionUploadImagePath==='function'){
            seedLocalUploadedImage(sessionUploadImagePath(data.threadId,imageIds[i]),blob,p?._uploadTransport||null)
          }
        }
      }
      if(draftBlobs.length&&typeof rememberDraftPhotoBlobs==='function'){
        rememberDraftPhotoBlobs(data.threadId,text,draftBlobs,photos[0]?._uploadTransport||null)
      }
    }
    item.sessionId=data.threadId;
    item.state='sent';
    optimisticItems(data.threadId).push(item);
    d.creatingItem=null;
    const draftKey='new:'+(d.root||'');
    if(draft===d||((!draft||draft.root!==d.root)&&promptDrafts.load(draftKey)===text)){
      promptDrafts.save(draftKey,'');
      if(typeof photoDrafts!=='undefined'&&photoDrafts)photoDrafts.clear(draftKey,{revoke:false});
    }
    promotePendingDraftSession(item.requestId,data.threadId,data.session,data);
    if(draft===d)navigateToTask(data.threadId,true);
    refresh()
  }catch(e){
    d.creatingItem=null;
    if(draft===d&&stillCurrent()){
      d.error=e.message;
      d.id=newDraftId();
      $('prompt').value=originalText;
      pendingPhotos=item.photos;
      renderDraftIntro();
      renderPendingPhotos();
      schedulePromptResize()
    }
  }finally{
    d.sending=false;
    removePendingDraftSession(item.requestId);
    if(draft===d&&stillCurrent())renderDraftComposer()
  }
}
