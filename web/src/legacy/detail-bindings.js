// Event wiring of the composer options, the confirmation buttons and the copy button.

$('final-only').addEventListener('change',event=>{
  if(!selected)return;
  finalOnly=event.target.checked;
  localStorage.setItem(finalOnlyKey+selected,String(finalOnly));
  for(const detail of messages.querySelectorAll('.process-details'))detail.open=!finalOnly
});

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
  btn.resetTimer=setTimeout(()=>{btn.textContent='复制终端命令'},1500)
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
