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

const EXTENSION_ITEM_ID_RE=/^[A-Za-z0-9._-]{1,128}$/;
function extensionItemId(value){
  return typeof value==='string'&&EXTENSION_ITEM_ID_RE.test(value)?value:null
}

function renderDetailArchiveBinding(binding){
  const el=$('detail-archive-binding');
  const menu=$('detail-archive-open');
  const guest=typeof isShareGuest==='function'&&isShareGuest();
  const title=guest?null:binding?.title;
  const url=title?safeArchiveBindingUrl(binding.url):null;
  const panel=typeof Tatai==='undefined'?null:Tatai.extensionPanels;
  const inPanel=Boolean(title&&binding.panelId&&binding.itemId&&panel?.hasPanel?.(binding.panelId));
  function openBinding(){
    if(typeof isShareGuest==='function'&&isShareGuest())return;
    if(typeof closeDetailMore==='function')closeDetailMore();
    if(inPanel&&panel.hasPanel(binding.panelId))panel.open(binding.panelId,{itemId:binding.itemId});
    else if(url)window.open(url,'_blank','noopener,noreferrer')
  }
  if(menu){
    menu.hidden=!(inPanel||url);
    menu.onclick=menu.hidden?null:openBinding
  }
  if(!el)return;
  if(!title){
    if(!el.hidden||el.dataset.sig){
      el.hidden=true;
      el.textContent='';
      delete el.dataset.sig
    }
    return
  }
  const sig=JSON.stringify([title,url,inPanel?binding.panelId:null,inPanel?binding.itemId:null]);
  if(el.dataset.sig===sig)return;
  const chip=document.createElement(inPanel?'button':url?'a':'span');
  chip.className=inPanel||url?'detail-archive-binding-link':'detail-archive-binding-chip';
  chip.title='问题档案：'+title+(inPanel||url?'（点击打开）':'');
  if(inPanel){
    chip.type='button';
    chip.onclick=openBinding
  }else if(url){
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

function renderDetailDispatchSource(task){
  const el=$('detail-dispatch-source');
  if(!el)return;
  const ds=task?.dispatch_source;
  if(!ds||(typeof isShareGuest==='function'&&isShareGuest())){
    el.hidden=true;el.textContent='';delete el.dataset.sig;return
  }
  const sourceId=typeof ds.source_session_id==='string'?ds.source_session_id:'';
  const hasSource=/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(sourceId)
    &&['team','session','schedule'].includes(ds.kind);
  const canJump=hasSource&&(ds.source_exists!==false||(typeof tasks!=='undefined'&&Array.isArray(tasks)&&tasks.some(x=>x.session_id===sourceId)));
  const role=ds.source_role_mention?'@'+ds.source_role_mention:'';
  const meta=[role,ds.source_team_name].filter(Boolean).join(' · ');
  const schedule=ds.schedule_name||ds.schedule_job_id||'定时任务';
  let prefix='',name='',suffix='',title='';
  if(hasSource){
    prefix='派发自 ·';name=ds.source_title||sourceId.slice(0,8);
    suffix=meta?'（'+meta+'）':'';
    if(ds.kind==='schedule')suffix+='（定时派发 · '+schedule+'）';
    title='派发自：'+name+suffix+(canJump?'（点击跳回原会话）':'')
  }else if(ds.kind==='schedule'){
    prefix='定时派发 ·';name=schedule;title='由定时任务「'+schedule+'」派发'
  }else if(ds.kind==='team'||ds.kind==='session'){
    prefix='派发自 ·';name=ds.source_title||'原会话';suffix=meta?'（'+meta+'）':'';title='派发自：'+name+suffix
  }else{
    prefix='本地接口派发';name=ds.caller?' · '+ds.caller:'';title=prefix+name;
    if(ds.channel_resolution==='default_team_fallback')title+='（未指定来源或编队，已按本机默认编队启动）'
  }
  const sig=JSON.stringify([sourceId,canJump,prefix,name,suffix,title]);
  if(el.dataset.sig===sig){el.hidden=false;return}
  const chip=document.createElement(canJump?'button':'span');
  chip.className=canJump?'detail-dispatch-source-link':'detail-dispatch-source-chip';chip.title=title;
  if(canJump){
    chip.type='button';chip.onclick=()=>{
      if(typeof isShareGuest==='function'&&isShareGuest())return;
      if(typeof closeDetailMore==='function')closeDetailMore();
      navigateToTask(sourceId,true)
    }
  }
  for(const [className,text] of [['detail-dispatch-source-label',prefix],['detail-dispatch-source-name',name],['detail-dispatch-source-meta',suffix]]){
    if(!text)continue;
    const part=document.createElement('span');part.className=className;part.textContent=text;chip.appendChild(part)
  }
  el.textContent='';el.appendChild(chip);el.dataset.sig=sig;el.hidden=false
}

const TOPIC_URL_SENSITIVE_KEYS=['token','secret','password','credential','signature'];

function safeTopicSourceUrl(raw){
  if(typeof raw!=='string')return null;
  if(!raw||raw.length>1000)return null;
  if(/[\s\x00-\x1f\x7f-\x9f]/.test(raw))return null;
  try{
    const url=new URL(raw);
    if((url.protocol!=='http:'&&url.protocol!=='https:')||!url.hostname)return null;
    if(url.username||url.password)return null;
    for(const key of url.searchParams.keys()){
      const lower=String(key||'').toLowerCase();
      if(TOPIC_URL_SENSITIVE_KEYS.some(word=>lower.includes(word)))return null
    }
    if(url.hash&&url.hash.includes('=')){
      const fragParams=new URLSearchParams(url.hash.replace(/^#[?#]?/,''));
      for(const key of fragParams.keys()){
        const lower=String(key||'').toLowerCase();
        if(TOPIC_URL_SENSITIVE_KEYS.some(word=>lower.includes(word)))return null
      }
    }
    return raw
  }catch(e){return null}
}

function detailTopicMetricsText(task){
  if(!task)return '';
  const bits=[];
  if(typeof compactRowContextAlert==='function'){
    const alert=compactRowContextAlert(task);
    if(alert){
      const short=typeof contextTokensShort==='function'?contextTokensShort(alert.tokens):Math.round(alert.tokens/1000)+'K';
      bits.push('上下文 '+short+(alert.coldCache?' · 已冷':''))
    }
  }
  if(Number.isFinite(task.last_turn_tokens)){
    bits.push(typeof compactTokens==='function'?compactTokens(task.last_turn_tokens):String(task.last_turn_tokens)+' tok')
  }
  if(Number.isFinite(task.last_turn_duration_ms)){
    bits.push(typeof durationText==='function'?durationText(task.last_turn_duration_ms):Math.max(1,Math.round(task.last_turn_duration_ms/1000))+'s')
  }
  return bits.join(' · ')
}

function groupSiblingSessions(task){
  const gid=String(task?.group_id||'').trim();
  if(!gid||typeof tasks==='undefined'||!Array.isArray(tasks))return [];
  return tasks
    .filter(item=>item&&!item.board_archived&&item.is_repo_integrator!==true&&String(item.group_id||'').trim()===gid)
    .sort((a,b)=>{
      const pa=typeof isGroupTaskPending==='function'&&isGroupTaskPending(a)?1:0;
      const pb=typeof isGroupTaskPending==='function'&&isGroupTaskPending(b)?1:0;
      if(pa!==pb)return pb-pa;
      const ra=typeof isGroupTaskRunning==='function'&&isGroupTaskRunning(a)?1:0;
      const rb=typeof isGroupTaskRunning==='function'&&isGroupTaskRunning(b)?1:0;
      if(ra!==rb)return rb-ra;
      const ta=typeof promptTime==='function'?promptTime(a):Number(a.updated_at||a.last_activity_at||0);
      const tb=typeof promptTime==='function'?promptTime(b):Number(b.updated_at||b.last_activity_at||0);
      return tb-ta||String(a.session_id||'').localeCompare(String(b.session_id||''))
    })
}

function openNewGroupTopic(task){
  if(!task||typeof openNewTask!=='function')return;
  const host=task.team?.enabled?'team':(task.provider||'codex');
  const root=String(task.cwd||task.project_root||'').trim();
  const cleanGName=typeof safeCleanGroupName==='function'?safeCleanGroupName(task.group_name,task.group_id):(task.group_name||task.group_id||'');
  const safeUrl=safeTopicSourceUrl(task.source_url);
  const topicMeta={};
  if(task.group_id)topicMeta.group_id=task.group_id;
  if(cleanGName)topicMeta.group_name=cleanGName;
  if(task.source_kind)topicMeta.source_kind=task.source_kind;
  if(safeUrl)topicMeta.source_url=safeUrl;
  openNewTask({host,root,topicMeta:Object.keys(topicMeta).length?topicMeta:null})
}

function renderDetailTopicBar(task){
  const bar=typeof $==='function'?$('detail-topic-bar'):null;
  if(!bar)return;
  const safeUrl=task?safeTopicSourceUrl(task.source_url):null;
  const hasTopic=!!(task&&(task.group_id||task.group_name||task.topic_key||task.topic_title||task.source_kind||task.summary_one_liner||safeUrl));
  if(!hasTopic){
    if(!bar.hidden||bar.dataset.sig){
      bar.hidden=true;
      bar.replaceChildren();
      delete bar.dataset.sig
    }
    return
  }
  const guest=typeof isShareGuest==='function'&&isShareGuest();
  const cleanGName=(task.group_id||task.group_name)
    ?(typeof safeCleanGroupName==='function'?safeCleanGroupName(task.group_name,task.group_id):String(task.group_name||task.group_id||'').trim())
    :'';
  const cleanTitle=(typeof safeCleanTopicTitle==='function'?safeCleanTopicTitle(task,cleanGName):(task.topic_title||task.topic_key||task.title||''));
  const metricsText=detailTopicMetricsText(task);
  const siblings=groupSiblingSessions(task);
  const sibSig=siblings.map(s=>[
    s.session_id,
    typeof safeCleanTopicTitle==='function'?safeCleanTopicTitle(s,cleanGName):(s.topic_title||s.title||''),
    typeof groupTaskAttentionState==='function'?groupTaskAttentionState(s):(s.status||''),
  ]);
  const sig=JSON.stringify([
    task.session_id,task.group_id||'',cleanGName,task.topic_key||'',cleanTitle,
    task.source_kind||'',task.summary_one_liner||'',safeUrl||'',metricsText,guest?1:0,sibSig,
  ]);
  if(bar.dataset.sig===sig)return;

  const mainRow=document.createElement('div');
  mainRow.className='detail-topic-main';

  const breadcrumb=document.createElement('div');
  breadcrumb.className='detail-topic-breadcrumb';
  const crumbs=[];
  const srcLabel=typeof taskSourceKindLabel==='function'?taskSourceKindLabel(task.source_kind):'';
  if(srcLabel){
    const src=document.createElement('span');
    src.className='detail-topic-source';
    src.textContent=srcLabel;
    crumbs.push(src)
  }
  if(cleanGName){
    const gbtn=document.createElement(task.group_id?'button':'span');
    gbtn.className='detail-topic-group';
    if(task.group_id){
      gbtn.type='button';
      gbtn.title='切换到该群的话题列表（'+task.group_id+'）';
      gbtn.addEventListener('click',()=>{if(typeof jumpToGroup==='function')jumpToGroup(task.group_id)})
    }
    gbtn.textContent=cleanGName;
    crumbs.push(gbtn)
  }
  if(cleanTitle||task.topic_key){
    const topic=document.createElement('span');
    topic.className='detail-topic-title';
    topic.textContent=cleanTitle||task.topic_key;
    if(task.topic_key)topic.title='topic_key: '+task.topic_key;
    else topic.title=cleanTitle;
    crumbs.push(topic)
  }
  crumbs.forEach((node,idx)=>{
    if(idx>0){
      const sep=document.createElement('span');
      sep.className='detail-topic-crumb-sep';
      sep.setAttribute('aria-hidden','true');
      sep.textContent='›';
      breadcrumb.append(sep)
    }
    breadcrumb.append(node)
  });

  const actions=document.createElement('div');
  actions.className='detail-topic-actions';
  if(metricsText){
    const metrics=document.createElement('span');
    metrics.className='detail-topic-metrics';
    metrics.textContent=metricsText;
    metrics.title=metricsText;
    actions.append(metrics)
  }
  if(safeUrl){
    const link=document.createElement('a');
    link.className='detail-topic-source-link';
    link.href=safeUrl;
    link.target='_blank';
    link.rel='noopener noreferrer';
    link.textContent=typeof uiText==='function'?uiText('sidebar.openSourceUrl','↗ 打开原对话'):'↗ 打开原对话';
    link.title=safeUrl;
    actions.append(link)
  }
  if(!guest&&task.group_id){
    const newBtn=document.createElement('button');
    newBtn.type='button';
    newBtn.className='detail-topic-new-btn';
    newBtn.textContent=typeof uiText==='function'?uiText('sidebar.newGroupTopic','＋ 本群新话题'):'＋ 本群新话题';
    newBtn.title='在「'+(cleanGName||task.group_id)+'」下新建话题会话';
    newBtn.addEventListener('click',()=>openNewGroupTopic(task));
    actions.append(newBtn)
  }
  if(task.session_id){
    const copyBtn=document.createElement('button');
    copyBtn.type='button';
    copyBtn.id='detail-topic-copy-id';
    copyBtn.className='detail-topic-copy-id';
    const copyLabel=typeof uiText==='function'?uiText('sidebar.copySessionId','复制 ID'):'复制 ID';
    const copiedLabel=typeof uiText==='function'?uiText('sidebar.copiedSessionId','已复制 ID'):'已复制 ID';
    copyBtn.textContent=copyLabel;
    copyBtn.title='复制完整会话 ID：'+task.session_id;
    copyBtn.addEventListener('click',async()=>{
      const ok=typeof copyText==='function'?await copyText(task.session_id):false;
      copyBtn.textContent=ok?copiedLabel:'复制失败';
      clearTimeout(copyBtn.resetTimer);
      copyBtn.resetTimer=setTimeout(()=>{copyBtn.textContent=copyLabel},900)
    });
    actions.append(copyBtn)
  }

  mainRow.append(breadcrumb,actions);
  const rows=[mainRow];

  if(task.summary_one_liner){
    const sum=document.createElement('div');
    sum.className='detail-topic-summary';
    sum.textContent=task.summary_one_liner;
    sum.title=task.summary_one_liner;
    rows.push(sum)
  }

  if(siblings.length>=2){
    const switcher=document.createElement('div');
    switcher.className='detail-topic-switcher';
    switcher.setAttribute('role','navigation');
    switcher.setAttribute('aria-label',typeof uiText==='function'?uiText('sidebar.groupSiblingTopics','本群话题'):'本群话题');
    const swLabel=document.createElement('span');
    swLabel.className='detail-topic-switcher-label';
    swLabel.textContent=typeof uiText==='function'?uiText('sidebar.groupSiblingTopics','本群话题'):'本群话题';
    const swList=document.createElement('div');
    swList.className='detail-topic-switcher-list';
    for(const sib of siblings){
      const isActive=sib.session_id===task.session_id;
      const st=typeof groupTaskAttentionState==='function'?groupTaskAttentionState(sib):(sib.status==='running'?'running':sib.unread?'unread':'done');
      const pill=document.createElement('button');
      pill.type='button';
      pill.className='detail-topic-pill'+(isActive?' is-active':'')+(st==='pending'?' is-pending':st==='running'?' is-running':st==='unread'?' is-unread':'');
      pill.dataset.sessionId=sib.session_id;
      if(isActive)pill.setAttribute('aria-current','true');
      const dot=document.createElement('span');
      dot.className='detail-topic-pill-dot is-'+st;
      dot.setAttribute('aria-hidden','true');
      const textEl=document.createElement('span');
      textEl.className='detail-topic-pill-text';
      const sibTitle=typeof safeCleanTopicTitle==='function'?safeCleanTopicTitle(sib,cleanGName):(sib.topic_title||sib.title||sib.session_id.slice(0,8));
      textEl.textContent=sibTitle;
      pill.title=sibTitle;
      pill.append(dot,textEl);
      pill.addEventListener('click',()=>{
        if(sib.session_id===task.session_id)return;
        if(typeof navigateToTask==='function')navigateToTask(sib.session_id,true);
        else if(typeof select==='function')select(sib.session_id,true)
      });
      swList.append(pill)
    }
    switcher.append(swLabel,swList);
    rows.push(switcher)
  }

  bar.replaceChildren(...rows);
  bar.dataset.sig=sig;
  bar.hidden=false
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
    if(data?.ok===true&&data.bound===true&&title){
      binding={title,url:safeArchiveBindingUrl(data.binding.url),
        panelId:extensionItemId(data.binding.panel_id),itemId:extensionItemId(data.binding.item_id)}
    }
  }catch(e){
    // The extension is optional, including when a remote board lacks this route.
  }finally{
    if(archiveBindingRequest===controller)archiveBindingRequest=null
  }
  if(controller.signal.aborted||selected!==id||key!==archiveBindingKey(id,findTask())
    ||(typeof selectionGeneration==='number'&&generation!==selectionGeneration)
    ||(typeof currentComputerEpoch==='function'&&epoch!==currentComputerEpoch()))return;
  archiveBindingBySession.set(key,{binding,expiresAt:Date.now()+(binding?60000:30000)});
  if(typeof showTask==='function'&&(['title','url','panelId','itemId'].some(field=>cached?.binding?.[field]!==binding?.[field])))showTask()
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
  renderDetailDispatchSource(selected?task:null);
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
  renderDetailDispatchSource(selected?task:null);
  const guest=typeof isShareGuest==='function'&&isShareGuest();
  const markReadBtn=$('mark-read-task');
  if(markReadBtn){
    markReadBtn.hidden=guest||!task?.unread;
    markReadBtn.disabled=!!task&&typeof readingIds!=='undefined'&&readingIds.has(readScope()+task.session_id);
    markReadBtn.setAttribute('aria-busy',String(markReadBtn.disabled))
  }
  if(typeof Tatai!=='undefined'){
    Tatai.schedules?.syncSessionButton(draft?null:task);
    Tatai.schedules?.syncSessionWatches?.(draft?null:task,typeof refresh==='function'?refresh:undefined)
  }
  if(!selected){
    renderDetailArchiveBinding(null);
    renderDetailTopicBar(null);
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
  $('detail-title').textContent=fullTitle;
  $('detail-title').title=(task&&!guest)?fullTitle+'（'+uiText('detail.renameDblClickTitle','双击重命名会话')+'）':'';
  if(typeof Tatai!=='undefined'&&Tatai.tabBadge&&typeof Tatai.tabBadge.setPageTitle==='function'){
    const navTitle=task?fullTitle:'';
    if(navTitle)Tatai.tabBadge.setPageTitle(navTitle);
  }
  syncTitleEditorUI(guest?null:task);
  const bindingKey=archiveBindingKey(selected,task);
  renderDetailArchiveBinding(bindingKey?archiveBindingBySession.get(bindingKey)?.binding:null);
  renderDetailTopicBar(task);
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
  }else if(!task?.needs_approval&&!task?.awaiting&&!task?.status_pending&&!task?.pending_questions?.length&&!task?.needs_input&&subs.length===1){
    statusEl.textContent=uiText('status.runningSubagentOne','正在执行 · 子代理 {name}',{name:subs[0].name});
    statusEl.className='status running';
    statusEl.title=subs[0].name+(subs[0].summary?'：'+subs[0].summary:'')
  }else if(!task?.needs_approval&&!task?.awaiting&&!task?.status_pending&&!task?.pending_questions?.length&&!task?.needs_input&&subs.length>1){
    statusEl.textContent=uiText('status.runningSubagentMany','正在执行 · 子代理 {name} 等 {count} 个',{name:subs[0].name,count:subs.length});
    statusEl.className='status running';
    statusEl.title=formatSubLines(subs)
  }else{
    statusEl.textContent=taskStatusLabel(task,true);
    statusEl.className='status '+(task?.needs_approval||task?.awaiting||task?.pending_questions?.length||(task?.status==='running'&&task?.needs_input)?'approval':task?.status==='running'?'running':'');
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
        :'合回后自动部署：已开启（点击关闭；允许模型在改动就绪时自动合回并部署，预览或暂缓时不触发）';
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
