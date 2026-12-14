// Cross-session references selected for the next user message.

const MAX_SESSION_REFS=3;
const SESSION_REF_SEARCH_LIMIT=8;
const sessionRefDrafts=new Map();
let sessionRefSearchTimer=0,sessionRefSearchController=null,sessionRefSearchSeq=0;
let sessionRefBarSignature='';

function sessionRefGuest(){
  return typeof isShareGuest==='function'&&isShareGuest()
}

function sessionRefScope(){
  return typeof activeComputerScope==='function'?activeComputerScope():''
}

function sessionRefTargetKey(){
  if(typeof selected!=='undefined'&&selected)return 'session:'+selected;
  return typeof draft!=='undefined'&&draft?'new:'+draft.root:''
}

function sessionRefTaskList(){
  return typeof tasks!=='undefined'&&Array.isArray(tasks)?tasks:[]
}

function sessionRefCurrentIsIntegrator(){
  return typeof selected!=='undefined'&&!!selected&&sessionRefTaskList().some(task=>
    task.session_id===selected&&task.is_repo_integrator===true)
}

function sessionRefsAvailable(){
  const input=$('prompt');
  return !!(input&&!input.disabled&&sessionRefTargetKey()&&!sessionRefGuest()&&!sessionRefCurrentIsIntegrator())
}

function normalizeSessionRef(item){
  const sid=typeof item?.session_id==='string'?item.session_id.toLowerCase():'';
  if(!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(sid))return null;
  const title=[item.custom_title,item.title,item.auto_title].find(value=>typeof value==='string'&&value.trim());
  return {
    session_id:sid,title:title?.trim()||sid,
    project_name:typeof item.project_name==='string'?item.project_name:'',
    provider:typeof item.provider==='string'?item.provider:''
  }
}

function normalizeSessionRefs(items){
  if(!Array.isArray(items))return [];
  const refs=new Map();
  for(const item of items){
    const ref=normalizeSessionRef(item);
    if(ref&&!refs.has(ref.session_id))refs.set(ref.session_id,ref);
    if(refs.size===MAX_SESSION_REFS)break
  }
  return [...refs.values()]
}

function sessionRefStorageKey(key,scope){
  return 'tower-session-refs:'+scope+key
}

function readSessionRefs(key,scope=sessionRefScope()){
  if(!key||sessionRefGuest())return [];
  const storageKey=sessionRefStorageKey(key,scope);
  if(!sessionRefDrafts.has(storageKey)){
    let refs=[];
    try{refs=normalizeSessionRefs(JSON.parse(globalThis.localStorage?.getItem(storageKey)||'null'))}catch(e){}
    sessionRefDrafts.set(storageKey,refs)
  }
  return sessionRefDrafts.get(storageKey)
}

function getActiveSessionRefs(){
  return sessionRefCurrentIsIntegrator()?[]:readSessionRefs(sessionRefTargetKey())
}

function saveSessionRefs(key,refs,scope=sessionRefScope()){
  if(!key||sessionRefGuest())return;
  const storageKey=sessionRefStorageKey(key,scope);
  sessionRefDrafts.set(storageKey,refs);
  try{
    if(refs.length)globalThis.localStorage?.setItem(storageKey,JSON.stringify(refs));
    else globalThis.localStorage?.removeItem(storageKey)
  }catch(e){}
  if(key===sessionRefTargetKey()&&scope===sessionRefScope()){
    renderSessionRefBar();
    if(typeof syncActiveDraftState==='function')syncActiveDraftState();
    if(typeof schedulePromptResize==='function')schedulePromptResize()
  }
}

function sessionRefCandidateAllowed(item){
  const sid=item?.session_id?.toLowerCase?.();
  return !!sid&&(typeof selected==='undefined'||sid!==String(selected||'').toLowerCase())&&
    item.is_repo_integrator!==true&&item.is_draft_creating!==true&&item.is_team_worker!==true&&
    !item.integrator_row&&!item.worktree_deploy_source&&!item._worktree_wait_placeholder&&!item.board_archived
}

function addSessionRef(item){
  if(!sessionRefsAvailable()||!sessionRefCandidateAllowed(item))return false;
  const ref=normalizeSessionRef(item),refs=getActiveSessionRefs();
  if(!ref||refs.some(entry=>entry.session_id===ref.session_id))return false;
  const task=sessionRefTaskList().find(entry=>entry.session_id===ref.session_id);
  if(task&&!sessionRefCandidateAllowed(task))return false;
  if(refs.length>=MAX_SESSION_REFS){
    const message='最多引用 '+MAX_SESSION_REFS+' 个会话，请先移除一个。';
    if(globalThis.Tatai?.toast?.show)globalThis.Tatai.toast.show(message);
    else if(typeof showListNotice==='function')showListNotice(message);
    return false
  }
  saveSessionRefs(sessionRefTargetKey(),[...refs,ref]);
  return true
}

function removeSessionRef(sessionId){
  const refs=getActiveSessionRefs();
  const next=refs.filter(ref=>ref.session_id!==sessionId);
  if(next.length!==refs.length)saveSessionRefs(sessionRefTargetKey(),next)
}

function clearSessionRefsForKey(key,scope=sessionRefScope()){
  saveSessionRefs(key,[],scope)
}

function renderSessionRefBar(){
  const bar=$('session-ref-bar'),picker=$('session-ref-picker');
  if(!bar&&!picker)return;
  const available=sessionRefsAvailable();
  if(picker)picker.hidden=!available;
  if(!available&&typeof closeTeamMentionPopover==='function')closeTeamMentionPopover();
  if(!bar)return;
  const refs=available?getActiveSessionRefs():[];
  bar.hidden=!refs.length;
  const signature=JSON.stringify([sessionRefScope(),sessionRefTargetKey(),refs]);
  if(signature===sessionRefBarSignature)return;
  sessionRefBarSignature=signature;
  const chips=refs.map(ref=>{
    const chip=document.createElement('span');
    chip.className='session-ref-draft-chip';
    const title=document.createElement('span');
    title.className='session-ref-title';
    title.textContent=ref.title;
    const remove=document.createElement('button');
    remove.type='button';
    remove.className='session-ref-remove';
    remove.textContent='×';
    remove.setAttribute('aria-label','移除引用 · '+ref.title);
    remove.addEventListener('click',()=>{
      removeSessionRef(ref.session_id);
      $('prompt')?.focus()
    });
    chip.title=[ref.title,ref.project_name].filter(Boolean).join(' · ');
    if(ref.provider)chip.append(hostIcon(ref.provider));
    chip.append(title,remove);
    return chip
  });
  bar.replaceChildren(...chips)
}

function cancelSessionRefSearch(){
  clearTimeout(sessionRefSearchTimer);
  sessionRefSearchTimer=0;
  sessionRefSearchController?.abort();
  sessionRefSearchController=null;
  sessionRefSearchSeq++
}

function searchReferenceableSessions(query,callback){
  cancelSessionRefSearch();
  if(!sessionRefsAvailable()){callback([]);return}
  const q=String(query||'').trim().slice(0,200),needle=q.toLowerCase();
  const taskList=sessionRefTaskList();
  const byId=new Map(taskList.map(task=>[String(task.session_id||'').toLowerCase(),task]));
  const activeRefs=new Set(getActiveSessionRefs().map(ref=>ref.session_id));
  const collect=(candidates,hits=[])=>{
    const refs=new Map();
    for(const item of [...candidates,...hits]){
      const ref=normalizeSessionRef(item);
      if(!ref||!sessionRefCandidateAllowed(byId.get(ref.session_id)||item)||
        activeRefs.has(ref.session_id)||refs.has(ref.session_id))continue;
      refs.set(ref.session_id,{...ref,snippet:item.snippet||''});
      if(refs.size===SESSION_REF_SEARCH_LIMIT)break
    }
    return [...refs.values()]
  };
  const timestamp=task=>Number(task.last_activity_at||task.updated_at||task.created_at)||0;
  const local=taskList.filter(item=>sessionRefCandidateAllowed(item)&&
    [item.title,item.auto_title,item.custom_title,item.project_name,item.session_id]
      .some(value=>String(value||'').toLowerCase().includes(needle)))
    .sort((a,b)=>timestamp(b)-timestamp(a));
  callback(collect(local));
  if(!q)return;
  const seq=sessionRefSearchSeq,scope=sessionRefScope(),key=sessionRefTargetKey();
  const current=()=>seq===sessionRefSearchSeq&&scope===sessionRefScope()&&key===sessionRefTargetKey()&&sessionRefsAvailable();
  sessionRefSearchTimer=setTimeout(async()=>{
    if(!current())return;
    sessionRefSearchTimer=0;
    const controller=sessionRefSearchController=new AbortController();
    try{
      const data=await fetchBoardJson('/api/sessions/search?q='+encodeURIComponent(q)+'&limit='+SESSION_REF_SEARCH_LIMIT,{signal:controller.signal});
      if(!current()||!Array.isArray(data?.matches))return;
      const hits=data.matches.map(hit=>({...hit,...byId.get(String(hit?.session_id||'').toLowerCase()),snippet:hit?.snippet}));
      callback(collect(local,hits))
    }catch(e){
      // Local titles remain available if the computer cannot search transcripts.
    }finally{
      if(sessionRefSearchController===controller)sessionRefSearchController=null
    }
  },180)
}

function sessionRefChipsNode(refs){
  if(sessionRefGuest()||!Array.isArray(refs)||!refs.length)return null;
  const items=normalizeSessionRefs(refs);
  if(!items.length)return null;
  const chips=document.createElement('div'),scope=sessionRefScope();
  chips.className='session-ref-chips';
  chips.setAttribute('aria-label','引用会话');
  for(const ref of items){
    const chip=document.createElement('button');
    chip.type='button';
    chip.className='session-ref-message-chip';
    chip.title=[ref.title,ref.project_name].filter(Boolean).join(' · ');
    const title=document.createElement('span');
    title.className='session-ref-title';
    title.textContent=ref.title;
    if(ref.provider)chip.append(hostIcon(ref.provider));
    chip.append(title);
    if(ref.project_name){
      const project=document.createElement('span');
      project.className='session-ref-project';
      project.textContent=ref.project_name;
      chip.append(project)
    }
    chip.addEventListener('click',()=>{
      if(!sessionRefGuest()&&scope===sessionRefScope())navigateToTask(ref.session_id,true)
    });
    chips.append(chip)
  }
  return chips
}
