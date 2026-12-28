// Drafts: a new session whose composer sends the first message.

const pendingNewSessions=new Map();
const NEW_SESSION_CONFIRM_MS=30000;
const OPEN_DRAFT_LIMIT=8;
const DRAFT_HOSTS=['codex','claude','antigravity','team','trae'];
const openDrafts=new Map();
let openDraftPhotoStorage=null;
let draftDockSignature='';

function draftGuest(){
  return typeof isShareGuest==='function'&&isShareGuest()
}

function hydrateOpenDrafts(scope=pendingNewSessionScope()){
  if(draftGuest())return [];
  if(openDrafts.has(scope))return openDrafts.get(scope);
  let saved=[];
  try{
    const data=JSON.parse(globalThis.localStorage?.getItem('tower-open-drafts:'+scope)||'null');
    if(Array.isArray(data)){
      const roots=new Set();
      saved=data.filter(item=>typeof item?.id==='string'&&typeof item.root==='string')
        .sort((a,b)=>(b.updatedAt||0)-(a.updatedAt||0))
        .filter(item=>{
          if(roots.has(item.root))return false;
          roots.add(item.root);
          return true
        }).slice(0,OPEN_DRAFT_LIMIT)
    }
  }catch(e){}
  openDrafts.set(scope,saved);
  return saved
}

function getOpenDrafts(){
  return hydrateOpenDrafts()
}

function setOpenDrafts(scope,items){
  const saved=items.sort((a,b)=>b.updatedAt-a.updatedAt).slice(0,OPEN_DRAFT_LIMIT);
  openDrafts.set(scope,saved);
  try{
    const key='tower-open-drafts:'+scope;
    if(saved.length)globalThis.localStorage?.setItem(key,JSON.stringify(saved));
    else globalThis.localStorage?.removeItem(key)
  }catch(e){}
}

function saveOpenDraftPrompt(d,text){
  const scopeFn=typeof activeComputerScope==='function'?activeComputerScope:null;
  // The computer switch event arrives after the active computer has changed.
  const previous=scopeFn?.draftOverride;
  if(scopeFn)scopeFn.draftOverride=d.scope;
  try{promptDrafts.save('new:'+d.root,text)}
  finally{if(scopeFn)scopeFn.draftOverride=previous}
}

function scopeOpenDraftPhotos(){
  if(typeof photoDrafts==='undefined'||!photoDrafts||openDraftPhotoStorage?.store===photoDrafts)return;
  // Keep the composer API's new:<root> keys. Scope those keys at the photo store boundary.
  const scopedKey=(key,scope)=>key?.startsWith('new:')?scope+key:key;
  const methods={};
  for(const method of ['stash','persist','clear','restore']){
    if(typeof photoDrafts[method]!=='function')continue;
    const call=methods[method]=photoDrafts[method].bind(photoDrafts);
    photoDrafts[method]=(key,arg)=>{
      const scope=pendingNewSessionScope();
      if(method!=='restore'||!key?.startsWith('new:'))return call(scopedKey(key,scope),arg);
      return call(scopedKey(key,scope),loaded=>{
        if(scope===pendingNewSessionScope())arg?.(loaded)
      })
    }
  }
  openDraftPhotoStorage={store:photoDrafts,...methods}
}

function syncActiveDraftState({saveContent=false,touch=false}={}){
  if(!draft||draft.completed||draft.discarded||draftGuest()||draft.sending)return;
  const d=draft,scope=d.scope;
  const text=$('prompt')?.value||'';
  const photoCount=typeof pendingPhotos==='undefined'?0:pendingPhotos.length;
  if(typeof readSessionRefs==='function')d.refCount=readSessionRefs('new:'+d.root,d.scope).length;
  if(saveContent)saveOpenDraftPrompt(d,text);
  const items=hydrateOpenDrafts(scope);
  const old=items.find(item=>item.id===d.id);
  const now=Date.now();
  const record={
    id:d.id,root:d.root,name:d.name,target:d.target,host:d.host,model:d.model,effort:d.effort,
    team:d.team,teamCustomized:d.teamCustomized,
    worktreeMode:d.worktree?.manualMode||null,
    worktreeAutoMerge:d.worktree?.autoMergeManual?d.worktree.autoMerge:null,
    worktreeAutoDeploy:d.worktree?.autoDeployManual?d.worktree.autoDeploy:null,
    worktreeBaseRef:d.worktree?.baseRef||'',
    previewText:text.trimStart().split(/\r?\n/,1)[0].slice(0,160),
    photoCount,refCount:d.refCount||0,
    createdAt:old?.createdAt??now,updatedAt:old?.updatedAt??now
  };
  const serialized=JSON.stringify(record);
  if(touch||serialized!==JSON.stringify(old)){
    // Keep saved configuration independent from the live team editor.
    setOpenDrafts(scope,[{...JSON.parse(serialized),updatedAt:now},...items.filter(item=>item.root!==d.root)])
  }
  renderDraftDock()
}

function renderDraftDock(){
  const dock=$('draft-dock');
  if(!dock)return;
  const visible=getOpenDrafts().filter(item=>!pendingNewSessions.get(item.id)?.draftRef?.sending);
  const active=typeof draft==='undefined'?null:draft?.id;
  const signature=JSON.stringify(visible.map(item=>[item.id,item.name,item.root,item.host,item.previewText,item.photoCount,item.refCount,item.id===active]));
  dock.hidden=!visible.length;
  if(signature===draftDockSignature)return;
  draftDockSignature=signature;
  if(!visible.length){dock.replaceChildren();return}
  const head=document.createElement('div');
  head.className='draft-dock-head';
  head.textContent='新建会话草稿';
  const rows=document.createElement('div');
  rows.className='draft-dock-list';
  const scrollTop=dock.querySelector?.('.draft-dock-list')?.scrollTop||0;
  for(const item of visible){
    const row=document.createElement('div');
    row.className='draft-dock-row'+(item.id===active?' selected':'');
    const open=document.createElement('button');
    open.type='button';
    open.className='draft-dock-open';
    if(item.id===active)open.setAttribute('aria-current','true');
    const meta=document.createElement('span');
    meta.className='draft-dock-meta';
    const badge=document.createElement('span');
    badge.className='draft-dock-badge';
    badge.textContent='草稿';
    const project=document.createElement('span');
    project.className='draft-dock-project';
    project.textContent=item.name||item.root||'新会话';
    meta.append(badge);
    if(typeof hostIcon==='function')meta.append(hostIcon(item.host));
    meta.append(project);
    const preview=document.createElement('span');
    preview.className='draft-dock-preview';
    const details=[];
    if(item.photoCount)details.push('附件图片 ('+item.photoCount+')');
    if(item.refCount)details.push('引用会话 ('+item.refCount+')');
    preview.textContent=item.previewText||details.join(' · ')||'未输入内容 · 新会话';
    open.append(meta,preview);
    open.addEventListener('click',()=>navigateToSavedDraft(item.id));
    const close=document.createElement('button');
    close.className='draft-dock-close';
    close.type='button';
    close.title='丢弃草稿';
    close.setAttribute('aria-label','丢弃草稿 · '+project.textContent);
    close.textContent='×';
    close.addEventListener('click',event=>{
      event.stopPropagation();
      discardOpenDraft(item.id)
    });
    row.append(open,close);
    rows.append(row)
  }
  dock.replaceChildren(head,rows);
  rows.scrollTop=scrollTop
}

function removeOpenDraft(d,{revoke=true}={}){
  const items=hydrateOpenDrafts(d.scope);
  setOpenDrafts(d.scope,items.filter(item=>item.id!==d.id));
  saveOpenDraftPrompt(d,'');
  if(typeof clearSessionRefsForKey==='function')clearSessionRefsForKey('new:'+d.root,d.scope);
  scopeOpenDraftPhotos();
  openDraftPhotoStorage?.clear?.(d.scope+'new:'+d.root,{revoke});
  renderDraftDock()
}

function discardOpenDraft(draftId){
  const item=getOpenDrafts().find(d=>d.id===draftId);
  if(!item||pendingNewSessions.get(draftId)?.draftRef?.sending)return;
  const active=draft?.id===draftId;
  if(active){
    if(draft.sending||draft.discarded)return;
    draft.discarded=true;
    for(const photo of pendingPhotos){photo._removed=true;photo.preUpload?.controller?.abort();photo._cancelPreview?.()}
    openDraftPhotoStorage?.stash?.(draft.scope+'new:'+draft.root,pendingPhotos)
  }
  removeOpenDraft({...item,scope:pendingNewSessionScope()});
  if(active){
    const discard=$('draft-discard-btn');
    if(discard)discard.hidden=true;
    navigateBackToList()
  }
}

$('prompt')?.addEventListener?.('input',()=>{
  if(draft&&!selected&&!draft.sending)syncActiveDraftState({saveContent:true,touch:true})
});
$('draft-discard-btn')?.addEventListener?.('click',()=>{
  if(draft)discardOpenDraft(draft.id)
});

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
  const ordinary=tasks.filter(task=>task.is_repo_integrator!==true);
  if(total)total.textContent=ordinary.length;
  if(running)running.textContent=ordinary.filter(task=>task.status==='running'||task.status==='launching'||task.is_draft_creating).length;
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
  if(typeof expandProjectForTask==='function')expandProjectForTask(task);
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
  if(typeof expandProjectForTask==='function')expandProjectForTask(task);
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
  if(draftGuest())return;
  scopeOpenDraftPhotos();
  let restorePhotos=false;
  if(!pendingDraft||draft!==pendingDraft){
    saveListScroll();
    // Preserve the live send state when coming back through the project's + button.
    const scope=pendingNewSessionScope(),root=pendingDraft?.root||preset?.root||'';
    const inFlight=[...pendingNewSessions.values()].find(entry=>
      entry.scope===scope&&entry.draftRef?.sending&&entry.draftRef.root===root);
    if(inFlight)pendingDraft=inFlight.draftRef;
    select(null);
    if(pendingDraft?.sending){
      draft=pendingDraft;
      if(preset?.worktree&&preset.worktree!==draft.worktree&&typeof disposeWorktreeChoice==='function'){
        disposeWorktreeChoice(preset.worktree)
      }
      $('prompt').value='';
    }else{
      const saved=pendingDraft||getOpenDrafts().find(item=>item.root===root);
      const requestedHost=DRAFT_HOSTS.includes(preset?.host)?preset.host:null;
      const host=(saved&&preset?.preserveHostIfExisting?saved.host:requestedHost)||saved?.host||'team';
      const hostChanged=saved&&host!==saved.host;
      const worktree=preset?.worktree;
      const hasWorktreeOverride=worktree&&(worktree.manualMode||worktree.autoMergeManual||worktree.autoDeployManual||
        (worktree.baseRef&&worktree.baseRef!==(worktree.preflight?.current_branch||worktree.preflight?.base_ref)));
      draft={
        id:saved?.id||newDraftId(),scope,root,name:preset?.name||saved?.name||'',
        target:preset?.target||(hostChanged&&saved?.target?.projectId?null:saved?.target)||null,
        host,model:hostChanged?'':saved?.model||'',effort:hostChanged?'':saved?.effort||'',
        team:!hostChanged&&saved?.team?JSON.parse(JSON.stringify(saved.team)):null,
        teamDetailsExpanded:false,teamCustomized:!hostChanged&&!!saved?.teamCustomized,refCount:saved?.refCount||0,
        worktree:(!saved||hasWorktreeOverride)?worktree||null:null,
        savedWorktree:saved&&!hasWorktreeOverride?saved:null,
        topicMeta:preset?.topicMeta&&typeof preset.topicMeta==='object'?{...preset.topicMeta}:null,
        sending:false,error:''
      };
      if(worktree&&!draft.worktree&&typeof disposeWorktreeChoice==='function')disposeWorktreeChoice(worktree);
      $('prompt').value=promptDrafts.load('new:'+root);
      if(draft.host==='team'&&typeof ensureDraftTeamConfig==='function'){
        const loadDefaults=!draft.team;
        ensureDraftTeamConfig(draft);
        if(loadDefaults&&typeof loadTeamCatalog==='function')loadTeamCatalog(true)
      }
      restorePhotos=true
    }
  }
  document.body.classList.add('drafting');
  $('shell').classList.add('mobile-detail');
  renderDraftIntro();
  if(restorePhotos&&typeof switchPendingPhotos==='function')switchPendingPhotos(null,'new:'+draft.root);
  showTask();
  if(typeof renderSessionRefBar==='function')renderSessionRefBar();
  syncActiveDraftState({touch:true});
  renderDraftDock();
  schedulePromptResize();
  if(pendingDraft){if(typeof renderList==='function')renderList()}
  else $('prompt').focus()
}

function endDraft(){
  if(!draft)return;
  syncActiveDraftState({saveContent:true});
  if(!draft.completed&&!draft.discarded&&!draft.sending){
    openDraftPhotoStorage?.stash?.(draft.scope+'new:'+draft.root,pendingPhotos)
  }
  if(typeof disposeWorktreeChoice==='function')disposeWorktreeChoice(draft.worktree);
  for(const id of ['model-select','effort-select']){const control=$(id);if(control?.dataset)delete control.dataset.draft}
  settingsSignature='';
  $('settings-panel').hidden=true;
  if($('settings-backdrop'))$('settings-backdrop').hidden=true;
  const discard=$('draft-discard-btn');
  if(discard)discard.hidden=true;
  document.body.classList.remove('draft-claude');
  draft=null;
  document.body.classList.remove('drafting');
  renderDraftDock()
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
      if(host==='team'&&typeof ensureDraftTeamConfig==='function'){draft.team=null;draft.teamCustomized=false;draft.teamDetailsExpanded=false;ensureDraftTeamConfig(draft);loadTeamCatalog(true)}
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
    const choice=draft.worktree=updateWorktreeChoice(container,draft.worktree,{
      cwd:draft.target?.newFolder?draft.target.folderPath:draft.root,host:draft.host,
      team:draft.host==='team'&&typeof ensureDraftTeamConfig==='function'?ensureDraftTeamConfig(draft):null,
      newFolder:!!draft.target?.newFolder
    });
    const saved=draft.savedWorktree;
    draft.savedWorktree=null;
    if(saved&&choice){
      if(saved.worktreeMode)choice.manualMode=saved.worktreeMode;
      if(typeof saved.worktreeAutoMerge==='boolean'){
        choice.autoMerge=saved.worktreeAutoMerge;
        choice.autoMergeManual=true
      }
      if(typeof saved.worktreeAutoDeploy==='boolean'){
        choice.autoDeploy=saved.worktreeAutoDeploy;
        choice.autoDeployManual=true
      }
      if(choice.cwd&&saved.worktreeBaseRef&&choice.baseRef!==saved.worktreeBaseRef&&typeof refreshWorktreeChoice==='function'){
        choice.baseRef=saved.worktreeBaseRef;
        refreshWorktreeChoice(choice)
      }else if(typeof renderWorktreeChoice==='function')renderWorktreeChoice(choice)
    }
    container.addEventListener('change',()=>syncActiveDraftState());
    options.append(container)
  }
  if(draft.host==='team'&&typeof buildCompactTeamEditor==='function'){
    const tcfg=ensureDraftTeamConfig(draft);
    options.append(buildCompactTeamEditor(tcfg,()=>{if(draft)draft.teamCustomized=true;renderDraftIntro();renderDraftComposer()},{
      collapsible:true,expanded:Boolean(draft.teamDetailsExpanded),
      onToggleExpanded:expanded=>{if(!draft)return;draft.teamDetailsExpanded=expanded;renderDraftIntro()},
      onSelectPreset:id=>rememberLastTeamPresetId(id)
    }));
  }
  const note=document.createElement('p');
  note.className='draft-note';
  note.textContent=draft.host==='team'?'选定上方协同编队并在下方输入任务目标，各专职角色将通过中央上下文账本与同一本地工作区自动接力完成（左侧列表仅占一条）。':draft.host==='claude'?'看板新建的 Claude 会话运行于 Claude Code 命令行端，可在看板或终端继续。在下方输入第一条消息，可以添加或直接粘贴照片、视频。':draft.host==='antigravity'&&!antigravityUsesCli()?'在下方输入第一条消息，可以添加或直接粘贴照片、视频，发送后通过官方 Sidecar (agentapi) 直接在 Antigravity 桌面端创建原会话并开始执行（可在右上角选择初始模型）。':'在下方输入第一条消息，可以添加或直接粘贴照片、视频，发送后将按当前端权限档位通过本机 CLI 创建会话并开始执行。';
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


function draftTarget(d){
  if(d.root==='__chat__')return {chat:true};
  return d.target||{folderPath:d.folderPath||d.root||''}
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
    if(launch?.worktree_mode!=='worktree'||error.status!==409||!stillCurrent()||!d.worktree)throw error;
    const code=worktreeErrorCode(error);
    if(code!=='worktree_disk_confirm_required'||!error.data.preflight)throw error;
    launch=await worktreeLaunchChoice(d.worktree,error.data.preflight);
    return launch&&stillCurrent()?send(launch):null
  }
}

async function sendDraft(){
  const d=draft;
  if(!d||d.host==='trae'||d.sending||d.checkingWorktree)return;
  if(d.host==='antigravity'&&typeof activeAntigravityTransportWrite==='function'&&activeAntigravityTransportWrite()?.until===Infinity){
    d.error='正在切换通道，请稍候再创建会话';
    renderDraftComposer();
    return
  }
  const originalText=$('prompt').value,text=originalText.trim();
  if(!text&&!pendingPhotos.length)return;
  syncActiveDraftState({saveContent:true});
  const launchEpoch=pendingNewSessionEpoch(),launchScope=pendingNewSessionScope();
  const savedDraft=getOpenDrafts().find(entry=>entry.id===d.id);
  openDraftPhotoStorage?.stash?.(launchScope+'new:'+d.root,pendingPhotos);
  const stillCurrent=()=>samePendingNewSessionEpoch(launchEpoch)&&launchScope===pendingNewSessionScope();
  const item={requestId:d.id,text,photos:pendingPhotos,imageIds:[],state:'creating',baselineCount:0,baselineMatches:0,createdAt:Date.now()/1000};
  const refs=typeof getActiveSessionRefs==='function'?getActiveSessionRefs():[];
  if(refs.length)item.referenced_sessions=refs;
  if(typeof closeTeamMentionPopover==='function')closeTeamMentionPopover();
  const progress=label=>{
    item.progress=label;
    if(draft===d&&stillCurrent())renderDraftIntro()
  };
  d.creatingItem=item;
  d.sending=true;
  d.error='';
  registerPendingDraftSession(d,text,item.photos);
  renderDraftDock();
  $('prompt').value='';
  pendingPhotos=[];
  $('photo-input').value='';
  renderPendingPhotos();
  schedulePromptResize();
  conversationScroller.latest();
  renderDraftIntro();
  renderDraftComposer();
  let photoProgressTimer=0;
  try{
    const needsWorktree=d.worktree?.cwd&&typeof worktreeLaunchChoice==='function';
    if(needsWorktree)progress('正在确认工作区…');
    const launch=needsWorktree?await worktreeLaunchChoice(d.worktree):{};
    if(!stillCurrent())throw Error('电脑已切换，请切回原电脑重试创建');
    if(!launch)throw Error('');
    const {photos,imageIds}=item;
    if(photos.length)photoProgressTimer=setTimeout(()=>progress(photos.some(p=>p.kind==='video')?'正在上传视频…':'正在上传附件…'),200);
    const activeCompId=(typeof Tatai!=='undefined'&&typeof Tatai.computers?.activeId==='function')?(Tatai.computers.activeId()||''):'';
    const uploadTarget={targetKey:'draft:'+d.id,compId:activeCompId};
    const upload=(photo,opts)=>{
      if(!stillCurrent())throw Error('电脑已切换，请切回原电脑重试创建');
      return Tatai.net.upload('/api/drafts/'+d.id+'/uploads',photo.file,photo.type,{...opts,onProgress:event=>{
        opts?.onProgress?.(event);
        const now=Date.now();
        if(photo.kind==='video'&&now-(item._uploadProgressAt||0)>200){
          item._uploadProgressAt=now;progress('正在上传视频…'+(event.total>0?' '+Math.min(100,Math.round(event.loaded*100/event.total))+'%':''))
        }
      }})
    };
    if(typeof uploadPhotosConcurrently==='function'){
      await uploadPhotosConcurrently(photos,imageIds,upload,4,uploadTarget)
    }else{
      for(const photo of photos){
        const uploaded=await upload(photo);
        const result=await readJson(uploaded);
        if(!uploaded.ok)throw Error(uploadProblem(uploaded.status,result));
        imageIds.push(result.image_id)
      }
    }
    clearTimeout(photoProgressTimer);
    if(!stillCurrent())throw Error('电脑已切换，请切回原电脑重试创建');
    const target=draftTarget(d);
    const body={...target,prompt:text,host:d.host,draftId:d.id,image_ids:imageIds};
    if(d.topicMeta&&typeof d.topicMeta==='object'){
      for(const field of ['group_id','group_name','source_kind','source_url']){
        if(typeof d.topicMeta[field]==='string'&&d.topicMeta[field].trim())body[field]=d.topicMeta[field].trim()
      }
    }
    if(refs.length)body.referenced_sessions=refs.map(ref=>({session_id:ref.session_id}));
    if(d.host==='team'&&d.team){body.team=d.team;if(typeof rememberLastTeamPresetId==='function')rememberLastTeamPresetId(d.team.id)}
    if(d.host==='codex'||d.host==='claude'||(d.host==='antigravity'&&antigravityUsesCli())){
      if(d.model)body.model=d.model;
      if(d.effort)body.effort=d.effort
    }else if(d.host==='antigravity'){
      if(d.model)body.model=d.model
    }
    if(!stillCurrent())return;
    progress('正在连接宿主并创建会话…');
    const data=await createDraftThread(d,body,launch,()=>draft===d&&stillCurrent());
    if(!data)throw Error('');
    if(data.worktree_wait?.status==='waiting'||data.queued===true)data.threadId=data.threadId||data.session_id;
    else if(stillCurrent())await awaitNewSession(data,stillCurrent,progress);
    if(!data.threadId||!idPattern.test(data.threadId))throw Error('创建会话未返回有效会话 ID');
    d.completed=true;
    d.creatingItem=null;
    removeOpenDraft(d,{revoke:false});
    if(!stillCurrent()){
      if(draft===d)navigateBackToList();
      return
    }
    if(imageIds.length){
      const draftBlobs=[];
      for(let i=0;i<photos.length;i++){
        const p=photos[i];
        const blob=p?._uploadedBlob||p?.file||null;
        if(blob){
          draftBlobs.push(blob);
          if(i<imageIds.length&&typeof seedLocalUploadedImage==='function'&&typeof sessionUploadImagePath==='function'){
            (typeof seedLocalUploadedMedia==='function'?seedLocalUploadedMedia:seedLocalUploadedImage)(sessionUploadImagePath(data.threadId,imageIds[i]),blob,p?._uploadTransport||null)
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
    promotePendingDraftSession(item.requestId,data.threadId,data.session,data);
    if(draft===d)navigateToTask(data.threadId,true);
    refresh()
  }catch(e){
    if(d.completed)throw e;
    d.creatingItem=null;
    const items=hydrateOpenDrafts(d.scope);
    d.id=newDraftId();
    if(savedDraft)setOpenDrafts(d.scope,[
      {...savedDraft,id:d.id,updatedAt:Date.now()},...items.filter(entry=>entry.root!==d.root)
    ]);
    if(draft===d&&d.scope===pendingNewSessionScope()){
      d.error=e.message;
      $('prompt').value=originalText;
      pendingPhotos=item.photos;
      renderDraftIntro();
      renderPendingPhotos();
      schedulePromptResize()
    }else if(e.message){
      const error='创建会话失败：'+e.message;
      if(globalThis.Tatai?.toast?.show)globalThis.Tatai?.toast?.show?.(error,'error');
      else if(typeof showListNotice==='function')showListNotice(error)
    }
  }finally{
    clearTimeout(photoProgressTimer);
    d.sending=false;
    removePendingDraftSession(item.requestId);
    if(draft===d&&d.scope===pendingNewSessionScope())renderDraftComposer();
    renderDraftDock()
  }
}
