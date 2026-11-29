// Confirm-before-executing flow.

async function refreshConfirmation(){
  const id=selected,myEpoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  if(!id)return;
  try{
    const response=await fetch('/api/sessions/'+id+'/confirmation',{cache:'no-store'});
    if(!response.ok)throw Error('HTTP '+response.status);
    const data=await readJson(response);
    if(selected!==id||(typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch)))return;
    confirmationBySession.set(id,{...data,enabled:!!data.enabled});
    showTask()
  }catch(e){
    if(selected===id&&!(typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch))){
      confirmationBySession.set(id,{enabled:false,error:e.message});
      showTask()
    }
  }
}

async function resolveConfirmation(decision){
  const id=selected;
  if(!id)return false;
  const buttons=[$('confirm-execute'),$('edit-requirement'),$('cancel-execute')];
  buttons.forEach(button=>button.disabled=true);
  try{
    const response=await fetch('/api/sessions/'+id+'/confirmation/resolve',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({decision})});
    const data=await readJson(response);
    if(!response.ok)throw Error(data.error||'操作失败');
    await refreshFollowup();
    await refreshMessages();
    return true
  }catch(e){
    followup={...followup,notice:'需求确认失败：'+e.message};
    showTask();
    return false
  }finally{buttons.forEach(button=>button.disabled=false)}
}
