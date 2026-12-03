// Event wiring of the prompt box and the mobile viewport.

// Natural keyboard dismissal when tapping blank conversation space or dragging vertically >22px.
function setupConversationKeyboardDismiss(convEl){
  if(!convEl||typeof convEl.addEventListener!=='function')return;
  let touchStartY=null;
  convEl.addEventListener('click',event=>{
    if(!textEntryFocused())return;
    if(window.getSelection?.()?.toString?.())return;
    if(event.target?.closest?.('a,button,summary,input,textarea,select,img,.file-code-ref,.next-step'))return;
    document.activeElement?.blur?.()
  });
  convEl.addEventListener('touchstart',event=>{touchStartY=event.touches?.[0]?.clientY??null},{passive:true});
  convEl.addEventListener('touchmove',event=>{
    if(touchStartY===null||!textEntryFocused())return;
    const y=event.touches?.[0]?.clientY;
    if(Number.isFinite(y)&&Math.abs(touchStartY-y)>22){touchStartY=null;document.activeElement?.blur?.()}
  },{passive:true});
  const clearTouch=()=>{touchStartY=null};
  convEl.addEventListener('touchend',clearTouch,{passive:true});
  convEl.addEventListener('touchcancel',clearTouch,{passive:true})
}
if(typeof conversation!=='undefined')setupConversationKeyboardDismiss(conversation);

$('prompt').addEventListener('focus',()=>{if(typeof closeSettings==='function')closeSettings()});

$('prompt').addEventListener('input',()=>{
  if(selected){
    promptDrafts.save(selected,$('prompt').value);
    const current=tasks.find(x=>x.session_id===selected);
    if(current&&current.provider!=='trae')renderClaudeComposer(current,$('send'))
  }else if(draft)promptDrafts.save('new:'+draft.root,$('prompt').value);
  if(typeof updateTeamMentionPopover==='function')updateTeamMentionPopover();
  schedulePromptResize()
});
$('prompt').addEventListener('click',()=>{if(typeof updateTeamMentionPopover==='function')updateTeamMentionPopover()});
$('prompt').addEventListener('keyup',event=>{
  if(['ArrowLeft','ArrowRight','Home','End'].includes(event.key)&&typeof updateTeamMentionPopover==='function'){
    updateTeamMentionPopover()
  }
});

function refreshTeamFlowViewport(){
  const current=selected&&tasks.find(task=>task.session_id===selected);
  if(current?.team?.enabled)renderTeamFlowBar(current)
}

addEventListener('resize',schedulePromptResize);
addEventListener('resize',refreshTeamFlowViewport);
window.visualViewport?.addEventListener('resize',schedulePromptResize);

// Page/address-bar scrolling must not remeasure the composer or reposition
// the fixed shell. Only a focused input needs keyboard pan compensation.
window.visualViewport?.addEventListener('scroll',()=>{if(textEntryFocused())schedulePromptResize()});

document.addEventListener('focusin',schedulePromptResize);
document.addEventListener('focusout',schedulePromptResize);
addEventListener('orientationchange',schedulePromptResize);
addEventListener('orientationchange',refreshTeamFlowViewport);

$('prompt').addEventListener('keydown',event=>{
  if(typeof handleTeamMentionKeydown==='function'&&handleTeamMentionKeydown(event))return;
  if(event.key==='Enter'&&!event.shiftKey&&!event.isComposing){
    event.preventDefault();
    const send=$('send');
    if(send.dataset.mode==='send'&&!send.disabled)$('form').requestSubmit()
  }
});
