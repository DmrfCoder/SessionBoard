// Confirm-before-executing flow.

const confirmationResolutions=new Map(),confirmationSettingWrites=new Map();
const CONFIRMATION_SETTLED_MS=12000;
let confirmationFetch=null;

function confirmationScopeKey(id){
  return JSON.stringify([typeof activeComputerScope==='function'?activeComputerScope():'',id])
}

function confirmationResolutionFor(id,state){
  if(!state?.confirmation_pending)return null;
  const key=confirmationScopeKey(id),entry=confirmationResolutions.get(key);
  if(entry?.until<=Date.now()){confirmationResolutions.delete(key);return null}
  const token=state.client_request_id||state.original_prompt||'';
  return entry?.token===token?entry:null
}

function abortConfirmationFetch(){
  confirmationFetch?.controller.abort();
  confirmationFetch=null
}

function refreshConfirmation({force=false}={}){
  const id=selected,epoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const generation=typeof selectionGeneration==='number'?selectionGeneration:0;
  if(!id){abortConfirmationFetch();return}
  const key=JSON.stringify([id,epoch,generation]);
  if(!force&&confirmationFetch?.key===key)return confirmationFetch.promise;
  abortConfirmationFetch();
  const job={key,controller:new AbortController()};
  confirmationFetch=job;
  job.promise=readConfirmation(job,id,epoch,generation);
  return job.promise
}

async function readConfirmation(job,id,epoch,generation){
  const isCurrent=()=>confirmationFetch===job&&selected===id&&
    (typeof selectionGeneration!=='number'||selectionGeneration===generation)&&
    (typeof isCurrentComputerEpoch!=='function'||isCurrentComputerEpoch(epoch));
  try{
    const data=await fetchBoardJson('/api/sessions/'+id+'/confirmation',{signal:job.controller.signal});
    if(!isCurrent())return;
    const mutation=confirmationSettingWrites.get(confirmationScopeKey(id));
    if(mutation?.until>Date.now()){
      confirmationBySession.set(id,{...data,enabled:mutation.enabled,loading:mutation.until===Infinity})
    }else confirmationBySession.set(id,{...data,enabled:!!data.enabled});
    showTask()
  }catch(e){
    if(isCurrent()&&!confirmationBySession.has(id)){
      confirmationBySession.set(id,{enabled:false,error:e.message});
      showTask()
    }
  }finally{if(confirmationFetch===job)confirmationFetch=null}
}

async function setConfirmationEnabled(id,enabled){
  if(!id)return;
  const key=confirmationScopeKey(id),epoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const sameComputer=()=>typeof isCurrentComputerEpoch!=='function'||isCurrentComputerEpoch(epoch);
  const visible=()=>selected===id&&sameComputer();
  const previous=confirmationBySession.get(id),pending=confirmationSettingWrites.get(key);
  if(pending?.until===Infinity)return;
  const entry={enabled,until:Infinity};
  confirmationSettingWrites.set(key,entry);
  confirmationBySession.set(id,{...previous,enabled,loading:true});
  showTask();
  try{
    const data=await saveComposerSetting('/api/sessions/'+id+'/confirmation','PUT',{enabled},'保存失败');
    entry.enabled=!!data.enabled;
    entry.until=Date.now()+CONFIRMATION_SETTLED_MS;
    if(sameComputer())confirmationBySession.set(id,{...data,enabled:entry.enabled,loading:false});
    if(visible())void refreshConfirmation({force:true});
    setTimeout(()=>{if(confirmationSettingWrites.get(key)===entry)confirmationSettingWrites.delete(key)},CONFIRMATION_SETTLED_MS)?.unref?.()
  }catch(e){
    confirmationSettingWrites.delete(key);
    if(sameComputer())confirmationBySession.set(id,{...previous,enabled:previous?.enabled??!enabled,loading:false});
    if(visible())showTask();
    reportConfirmationError('确认开关保存失败：'+e.message,visible())
  }finally{if(visible())showTask()}
}

function reportConfirmationError(message,visible){
  if(typeof reportComposerActionError==='function')reportComposerActionError(message,visible);
  else if(globalThis.Tatai?.toast?.show)globalThis.Tatai?.toast?.show?.(message,'error');
  else if(visible){followup={...followup,notice:message};showTask()}
  else if(typeof showListNotice==='function')showListNotice(message)
}

async function resolveConfirmation(decision,{edit=false}={}){
  const id=selected,prior=followup;
  if(!id||!prior?.confirmation_pending||confirmationResolutionFor(id,prior))return false;
  const epoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const visible=()=>selected===id&&(typeof isCurrentComputerEpoch!=='function'||isCurrentComputerEpoch(epoch));
  const key=confirmationScopeKey(id),entry={token:prior.client_request_id||prior.original_prompt||'',until:Infinity};
  confirmationResolutions.set(key,entry);
  if(edit){
    const prompt=$('prompt');
    const text=prior.original_prompt||optimisticItems(id).at(-1)?.text||'';
    if(text&&prompt.value!==text)prompt.value=prompt.value?text+'\n\n'+prompt.value:text;
    if(typeof promptDrafts!=='undefined')promptDrafts.save(id,prompt.value);
    schedulePromptResize();
    prompt.focus()
  }
  showTask();
  try{
    const response=await fetch('/api/sessions/'+id+'/confirmation/resolve',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({decision})});
    const data=await readJson(response);
    if(!response.ok)throw Error(data.error||'操作失败');
    entry.until=Date.now()+CONFIRMATION_SETTLED_MS;
    setTimeout(()=>{if(confirmationResolutions.get(key)===entry)confirmationResolutions.delete(key)},CONFIRMATION_SETTLED_MS)?.unref?.();
    if(visible()){
      showTask();
      void refreshFollowup({force:true});
      void refreshMessages()
    }
    return true
  }catch(e){
    if(confirmationResolutions.get(key)===entry)confirmationResolutions.delete(key);
    if(visible()){
      if(!followup)followup=prior;
      showTask()
    }
    reportConfirmationError('需求确认失败：'+e.message,visible());
    return false
  }
}
