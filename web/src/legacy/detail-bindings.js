// Event wiring of the composer options, the confirmation buttons and the copy button.

function setFinalOnly(next){
  if(!selected)return;
  finalOnly=!!next;
  $('final-only').checked=finalOnly;
  const btn=$('final-only-btn');
  if(btn){
    btn.setAttribute('aria-pressed',String(finalOnly));
    btn.classList?.toggle?.('active',finalOnly)
  }
  try{localStorage.setItem(finalOnlyKey+selected,String(finalOnly))}catch(e){}
  messages.classList?.toggle?.('final-only-mode',finalOnly)
}

$('final-only').addEventListener('change',event=>setFinalOnly(event.target.checked));
$('final-only-btn')?.addEventListener('click',()=>setFinalOnly(!finalOnly));

$('clear-quote').addEventListener('click',()=>{quote=null;showTask()});

$('confirm-before').addEventListener('change',async event=>{
  const id=selected,enabled=event.target.checked;
  if(!id)return;
  confirmationBySession.set(id,{...(confirmationBySession.get(id)||{}),enabled,loading:true});
  showTask();
  try{
    const response=await fetch('/api/sessions/'+id+'/confirmation',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled})});
    const data=await readJson(response);
    if(!response.ok)throw Error(data.error||'保存失败');
    confirmationBySession.set(id,{...(confirmationBySession.get(id)||{}),...data,enabled:!!data.enabled,loading:false})
  }catch(e){
    confirmationBySession.set(id,{...(confirmationBySession.get(id)||{}),enabled:!enabled,loading:false});
    followup={...followup,notice:'确认开关保存失败：'+e.message}
  }finally{if(selected===id)showTask()}
});

$('copy-screen').addEventListener('click',async event=>{
  const btn=event.currentTarget,cmd=btn.dataset.cmd;
  if(!cmd)return;
  const ok=await copyText(cmd);
  btn.textContent=ok?'已复制命令':'复制失败';
  clearTimeout(btn.resetTimer);
  btn.resetTimer=setTimeout(()=>{
    btn.textContent='复制终端命令';
    if(typeof closeDetailMore==='function')closeDetailMore()
  },900)
});

$('copy-session-id')?.addEventListener('click',async event=>{
  const btn=event.currentTarget,task=tasks.find(x=>x.session_id===selected),sid=task?.native_session_id||selected;
  if(!sid)return;
  const ok=await copyText(sid);
  btn.textContent=ok?'已复制 ID':'复制失败';
  clearTimeout(btn.resetTimer);
  btn.resetTimer=setTimeout(()=>{
    btn.textContent='复制会话 ID';
    if(typeof closeDetailMore==='function')closeDetailMore()
  },900)
});

$('detail-archive-btn')?.addEventListener('click',async event=>{
  const btn=event.currentTarget,task=tasks.find(x=>x.session_id===selected);
  if(!task)return;
  await setArchived(task.session_id,!task.board_archived,btn);
  if(typeof closeDetailMore==='function')closeDetailMore()
});

$('rename-task-inline')?.addEventListener('click',()=>{if(typeof startTitleEdit==='function')startTitleEdit()});
$('share-session-btn')?.addEventListener('click',()=>{if(selected&&typeof openSessionShareModal==='function')openSessionShareModal(selected)});
$('team-mode-btn')?.addEventListener('click',()=>{if(selected&&typeof openSessionTeamModal==='function')openSessionTeamModal(selected)});
$('detail-title')?.addEventListener('dblclick',()=>{if(!(typeof isShareGuest==='function'&&isShareGuest())&&typeof startTitleEdit==='function')startTitleEdit()});
$('detail-rename-btn')?.addEventListener('click',()=>{if(typeof startTitleEdit==='function')startTitleEdit()});
$('detail-title-save')?.addEventListener('click',()=>{if(typeof submitTitleEdit==='function')submitTitleEdit()});
$('detail-title-cancel')?.addEventListener('click',()=>{if(typeof cancelTitleEdit==='function')cancelTitleEdit(true)});
$('detail-title-reset')?.addEventListener('click',()=>{if(typeof resetTitleEdit==='function')resetTitleEdit()});
$('detail-title-input')?.addEventListener('keydown',event=>{
  if(event.key==='Enter'){
    if(event.isComposing||event.keyCode===229)return;
    event.preventDefault();
    if(typeof submitTitleEdit==='function')submitTitleEdit()
  }else if(event.key==='Escape'){
    event.preventDefault();
    event.stopPropagation();
    if(typeof cancelTitleEdit==='function')cancelTitleEdit(true)
  }
});

; // An empty statement the original page had after resolveConfirmation; kept so the statement sequence stays identical.
$('confirm-execute').addEventListener('click',()=>resolveConfirmation('confirm'));
$('cancel-execute').addEventListener('click',()=>resolveConfirmation('cancel'));

$('edit-requirement').addEventListener('click',async()=>{
  const text=followup?.original_prompt||optimisticItems(selected).at(-1)?.text||'';
  if(await resolveConfirmation('cancel')){
    $('prompt').value=text;
    schedulePromptResize();
    $('prompt').focus()
  }
});
