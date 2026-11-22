// Approval card.

// One approval click at a time, with visible progress; a failure stays on the card (the 2 s refresh must not wipe it).
let approvalAttempt=null;

function currentApprovalAttempt(){
  return approvalAttempt&&approvalAttempt.id===selected&&approvalAttempt.ticket===followup?.approval?.ticket?approvalAttempt:null
}

function approvalHttpError(status){
  return status===403?'看板拒绝了这次操作，请重新打开个人看板链接后再试':status===502||status===504?'暂时连不上 Mac 上的看板':status===409?'这个批准请求已处理或已过期':'HTTP '+status
}

function startApproval(decision){
  if(currentApprovalAttempt()?.busy)return null;
  approvalAttempt={id:selected,ticket:followup?.approval?.ticket,busy:decision};
  showTask();
  return approvalAttempt
}

async function decide(decision,attempt=startApproval(decision)){
  if(!attempt)return;
  const id=attempt.id;
  try{
    const response=await fetch('/api/sessions/'+id+'/approval',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({decision,ticket:attempt.ticket})});
    let data={};
    try{data=await readJson(response)}catch(e){}
    if(!response.ok)throw Error(data.error||approvalHttpError(response.status));
    if(approvalAttempt===attempt)approvalAttempt=null;
    await refreshFollowup()
  }catch(e){
    if(approvalAttempt===attempt)approvalAttempt={...attempt,busy:null,error:(decision==='accept'?'批准':'拒绝')+'没有成功：'+(e instanceof TypeError?'网络请求失败':e.message)+'。可以再点一次。'};
    showTask()
  }
}
