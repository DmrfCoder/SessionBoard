// Event wiring of the prompt box and the mobile viewport.

$('prompt').addEventListener('input',()=>{
  if(selected){
    promptDrafts.save(selected,$('prompt').value);
    const current=tasks.find(x=>x.session_id===selected);
    if(current&&current.provider!=='trae')renderClaudeComposer(current,$('send'))
  }else if(draft)promptDrafts.save('new:'+draft.root,$('prompt').value);
  schedulePromptResize()
});

addEventListener('resize',schedulePromptResize);
window.visualViewport?.addEventListener('resize',schedulePromptResize);

// Page/address-bar scrolling must not remeasure the composer or reposition
// the fixed shell. Only a focused input needs keyboard pan compensation.
window.visualViewport?.addEventListener('scroll',()=>{if(textEntryFocused())schedulePromptResize()});

document.addEventListener('focusin',schedulePromptResize);
document.addEventListener('focusout',schedulePromptResize);
addEventListener('orientationchange',schedulePromptResize);

$('prompt').addEventListener('keydown',event=>{
  if(event.key==='Enter'&&!event.shiftKey&&!event.isComposing){
    event.preventDefault();
    const send=$('send');
    if(send.dataset.mode==='send'&&!send.disabled)$('form').requestSubmit()
  }
});
