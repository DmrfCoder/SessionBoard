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

$('confirm-before').addEventListener('change',event=>setConfirmationEnabled(selected,event.target.checked));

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
  const btn=event.currentTarget,sid=selected;
  if(!sid)return;
  const ok=await copyText(sid);
  btn.textContent=ok?'已复制 ID':'复制失败';
  clearTimeout(btn.resetTimer);
  btn.resetTimer=setTimeout(()=>{
    btn.textContent='复制会话 ID';
    if(typeof closeDetailMore==='function')closeDetailMore()
  },900)
});

$('detail-archive-btn')?.addEventListener('click',event=>{
  const btn=event.currentTarget,task=tasks.find(x=>x.session_id===selected);
  if(!task)return;
  setArchived(task.session_id,!task.board_archived,btn);
  if(typeof closeDetailMore==='function')closeDetailMore()
});

$('rename-task-inline')?.addEventListener('click',()=>{if(typeof startTitleEdit==='function')startTitleEdit()});
$('session-schedule-btn')?.addEventListener('click',()=>{
  if(typeof Tatai==='undefined'||!Tatai.schedules)return;
  const task=tasks.find(x=>x.session_id===selected);
  if(!draft&&Tatai.schedules.canScheduleSession(task))Tatai.schedules.open({sessionId:selected})
});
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

$('confirm-execute').addEventListener('click',()=>resolveConfirmation('confirm'));
$('cancel-execute').addEventListener('click',()=>resolveConfirmation('cancel'));
$('edit-requirement').addEventListener('click',()=>resolveConfirmation('cancel',{edit:true}));
