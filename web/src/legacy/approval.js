// Approval card.

// One approval click at a time, with visible progress; a failure stays on the card (the 2 s refresh must not wipe it).
const legacyApprovalAttempts=new Map();

function legacyApprovalKey(id,token){
  const scope=typeof activeComputerScope==='function'?activeComputerScope():'';
  return JSON.stringify([scope,id,token])
}

function legacyApprovalToken(state){
  return state?.approval?.ticket??state?.client_request_id??state?.approval?.detail??''
}

function currentApprovalAttempt(){
  if(followup?.status!=='needs_approval')return null;
  const key=legacyApprovalKey(selected,legacyApprovalToken(followup)),attempt=legacyApprovalAttempts.get(key);
  if(attempt?.until<=Date.now()){legacyApprovalAttempts.delete(key);return null}
  return attempt||null
}

function approvalHttpError(status){
  return status===403?'看板拒绝了这次操作，请重新打开个人看板链接后再试':status===502||status===504?'暂时连不上 Mac 上的看板':status===409?'这个批准请求已处理或已过期':'HTTP '+status
}

function startApproval(decision){
  const prev=currentApprovalAttempt();
  const id=selected,ticket=followup?.approval?.ticket;
  if(!id||followup?.status!=='needs_approval'||prev?.busy||prev?.resolved)return null;
  const token=legacyApprovalToken(followup);
  const key=legacyApprovalKey(id,token),attempt={id,ticket,token,key,busy:decision};
  legacyApprovalAttempts.set(key,attempt);
  showTask();
  return attempt
}

async function decide(decision,attempt=startApproval(decision)){
  if(!attempt)return;
  const id=attempt.id;
  try{
    const response=await fetch('/api/sessions/'+id+'/approval',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({decision,ticket:attempt.ticket})});
    let data={};
    try{data=await readJson(response)}catch(e){}
    if(!response.ok)throw Error(data.error||approvalHttpError(response.status));
    attempt.busy=null;
    attempt.resolved=true;
    const settledMs=12000;
    attempt.until=Date.now()+settledMs;
    setTimeout(()=>{if(legacyApprovalAttempts.get(attempt.key)===attempt)legacyApprovalAttempts.delete(attempt.key)},settledMs)?.unref?.();
    if(selected===id&&legacyApprovalKey(id,attempt.token)===attempt.key){
      showTask();
      void refreshFollowup({force:true})
    }
  }catch(e){
    attempt.busy=null;
    attempt.error=(decision==='accept'?'批准':'拒绝')+'没有成功：'+(e instanceof TypeError?'网络请求失败':e.message)+'。可以再点一次。';
    attempt.until=Date.now()+30000;
    setTimeout(()=>{if(legacyApprovalAttempts.get(attempt.key)===attempt)legacyApprovalAttempts.delete(attempt.key)},30000)?.unref?.();
    const visible=selected===id&&legacyApprovalKey(id,attempt.token)===attempt.key&&currentApprovalAttempt()===attempt;
    if(visible)showTask();
    if(globalThis.Tatai?.toast?.show)globalThis.Tatai?.toast?.show?.(attempt.error,'error');
    else if(!visible&&typeof showListNotice==='function')showListNotice(attempt.error)
  }
}
