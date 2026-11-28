// Drafts: a new session whose composer sends the first message.

function newDraftId(){
  return crypto.randomUUID?crypto.randomUUID():'10000000-1000-4000-8000-100000000000'.replace(/[018]/g,c=>(c^crypto.getRandomValues(new Uint8Array(1))[0]&15>>c/4).toString(16))
}

function startDraft(preset){
  saveListScroll();
  select(null);
  draft={host:['claude','antigravity','team'].includes(preset.host)?preset.host:'codex',root:preset.root||'',name:preset.name||'',target:preset.target||null,id:newDraftId(),sending:false,error:'',trusted:null,trust:!!preset.target?.trustFolder,model:'',effort:'',team:null};
  if(draft.host==='team'&&typeof loadTeamCatalog==='function'){loadTeamCatalog();ensureDraftTeamConfig(draft)}
  document.body.classList.add('drafting');
  $('shell').classList.add('mobile-detail');
  $('prompt').value=promptDrafts.load('new:'+draft.root);
  if(typeof switchPendingPhotos==='function')switchPendingPhotos(null,'new:'+(draft.root||''));
  renderDraftIntro();
  showTask();
  schedulePromptResize();
  $('prompt').focus()
}

function endDraft(){
  if(!draft)return;
  for(const id of ['model-select','effort-select'])delete $(id).dataset.draft;
  settingsSignature='';
  $('settings-panel').hidden=true;
  if($('settings-backdrop'))$('settings-backdrop').hidden=true;
  document.body.classList.remove('draft-claude');
  promptDrafts.save('new:'+draft.root,$('prompt').value);
  if(typeof photoDrafts!=='undefined'&&photoDrafts)photoDrafts.stash('new:'+(draft.root||''),pendingPhotos);
  draft=null;
  document.body.classList.remove('drafting')
}

function renderDraftIntro(){
  const box=document.createElement('div');
  box.className='draft-intro';
  const title=document.createElement('strong');
  title.textContent='在「'+draft.name+'」里新建会话';
  const path=document.createElement('div');
  path.className='draft-path';
  path.textContent=draft.root;
  const hosts=document.createElement('div');
  hosts.className='host-choice draft-hosts';
  hosts.setAttribute('role','group');
  hosts.setAttribute('aria-label','在哪个应用里新建');
  for(const [host,label] of [['codex','ChatGPT'],['claude','Claude'],['antigravity','Antigravity'],['team','多 Agent 协同']]){
    const b=document.createElement('button');
    b.type='button';
    b.dataset.host=host;
    b.setAttribute('aria-pressed',String(draft.host===host));
    b.append(hostIcon(host),document.createTextNode(label));
    b.addEventListener('click',()=>{
      if(!draft||draft.sending||draft.host===host)return;
      draft.host=host;
      draft.model='';
      draft.effort='';
      if(host==='team'&&typeof ensureDraftTeamConfig==='function'){loadTeamCatalog();ensureDraftTeamConfig(draft)}
      for(const id of ['model-select','effort-select'])delete $(id).dataset.draft;
      if(draft.target?.projectId)draft.target=null;
      renderDraftIntro();
      renderDraftComposer()
    });
    hosts.append(b)
  }
  const options=document.createElement('div');
  options.className='draft-options';
  if(draft.host==='team'&&typeof buildCompactTeamEditor==='function'){
    const tcfg=ensureDraftTeamConfig(draft);
    options.append(buildCompactTeamEditor(tcfg,()=>{renderDraftIntro();renderDraftComposer()}));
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
    const response=await fetch('/api/folders?path='+encodeURIComponent(d.root),{cache:'no-store'});
    const data=await readJson(response);
    d.trusted=response.ok?data.claudeTrusted===true:true
  }catch(e){d.trusted=true}
  if(draft===d)renderDraftIntro()
}

async function draftTarget(d){
  const response=await fetch('/api/projects'+(hookQueuedProvider(d.host)?'?host='+encodeURIComponent(d.host):''),{cache:'no-store'});
  const data=await readJson(response);
  if(!response.ok)throw Error(data.error||'读取项目失败');
  const project=(data.projects||[]).find(item=>item.rootPath===d.root);
  return project?{projectId:project.projectId}:{folderPath:d.root}
}

async function sendDraft(){
  const d=draft;
  if(!d||d.sending)return;
  const text=$('prompt').value.trim();
  if(!text&&!pendingPhotos.length)return;
  d.sending=true;
  d.error='';
  renderDraftComposer();
  try{
    const imageIds=[];
    const activeCompId=(typeof Tatai!=='undefined'&&typeof Tatai.computers?.activeId==='function')?(Tatai.computers.activeId()||''):'';
    const uploadTarget={targetKey:'draft:'+d.id,compId:activeCompId};
    if(typeof uploadPhotosConcurrently==='function'){
      await uploadPhotosConcurrently(pendingPhotos,imageIds,photo=>Tatai.net.upload('/api/drafts/'+d.id+'/uploads',photo.file,photo.type),4,uploadTarget)
    }else{
      for(const photo of pendingPhotos){
        const uploaded=await Tatai.net.upload('/api/drafts/'+d.id+'/uploads',photo.file,photo.type);
        const result=await readJson(uploaded);
        if(!uploaded.ok)throw Error(result.error||'图片上传失败');
        imageIds.push(result.image_id)
      }
    }
    if((d.host==='claude'||(d.host==='team'&&typeof teamUsesClaude==='function'&&teamUsesClaude(d.team)))&&d.trusted===false&&!d.trust&&!d.target?.trustFolder)throw Error('Claude 还没信任过这个文件夹，请先勾选上方的"我信任这个文件夹"');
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
    const response=await fetch('/api/threads',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const data=await readJson(response);
    if(!response.ok)throw Error(data.error||'创建失败');
    if(draft!==d)return;
    if(data.threadId&&imageIds.length){
      const draftBlobs=[];
      for(let i=0;i<pendingPhotos.length;i++){
        const p=pendingPhotos[i];
        const blob=p?._uploadedBlob||p?.file||null;
        if(blob){
          draftBlobs.push(blob);
          if(i<imageIds.length&&typeof seedLocalUploadedImage==='function'&&typeof sessionUploadImagePath==='function'){
            seedLocalUploadedImage(sessionUploadImagePath(data.threadId,imageIds[i]),blob,p?._uploadTransport||null)
          }
        }
      }
      if(draftBlobs.length&&typeof rememberDraftPhotoBlobs==='function'){
        rememberDraftPhotoBlobs(data.threadId,text,draftBlobs,pendingPhotos[0]?._uploadTransport||null)
      }
    }
    $('send').textContent='正在启动…';
    await awaitNewSession(data);
    promptDrafts.save('new:'+d.root,'');
    if(typeof photoDrafts!=='undefined'&&photoDrafts)photoDrafts.clear('new:'+(d.root||''),{revoke:draft!==d});
    if(draft!==d)return;
    $('prompt').value='';
    clearPendingPhotos();
    await refresh();
    if(draft!==d)return;
    if(data.threadId&&idPattern.test(data.threadId)){navigateToTask(data.threadId,true);refresh()}else{endDraft();navigateBackToList()}
  }catch(e){d.error=e.message;d.id=newDraftId()}finally{d.sending=false;if(draft===d)renderDraftComposer()}
}
