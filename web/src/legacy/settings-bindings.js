// Event wiring of the settings panel.

$('model-select').addEventListener('change',event=>{
  if(draft&&!selected){
    draft.model=event.target.value;
    if(draft.host==='codex')draft.effort='';
    renderDraftComposer();
    return
  }
  chosenModel=event.target.value;
  const p=selectedProvider()||'codex';
  if(p==='codex')chosenEffort=chosenModel?(modelCatalog.find(x=>x.id===chosenModel)?.default_effort||''):'';
  settingsSignature='';
  showTask()
});

$('effort-select').addEventListener('change',event=>{
  if(draft&&!selected){
    draft.effort=event.target.value;
    renderDraftComposer();
    return
  }
  chosenEffort=event.target.value;
  settingsSignature='';
  showTask()
});

$('settings-toggle').addEventListener('click',()=>{
  const panel=$('settings-panel'),expanded=panel.hidden;
  if(expanded&&typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.closePermissionPanel==='function')Tatai.approvals.closePermissionPanel();
  panel.hidden=!expanded;
  if($('settings-backdrop'))$('settings-backdrop').hidden=!expanded;
  $('settings-toggle').setAttribute('aria-expanded',String(expanded));
  if(expanded)syncSettingChips()
});

const dismissSettingsBackdrop=event=>{
  const panel=$('settings-panel');
  if(!panel||panel.hidden)return;
  closeSettings();
  if(typeof consumePopoverDismissEvent==='function')consumePopoverDismissEvent(event);
  else{event?.preventDefault?.();event?.stopPropagation?.()}
  if(event?.type==='pointerdown'&&typeof armPopoverClickGuard==='function')armPopoverClickGuard(event)
};
$('settings-backdrop')?.addEventListener('pointerdown',dismissSettingsBackdrop);
$('settings-backdrop')?.addEventListener('click',dismissSettingsBackdrop);

$('agy-transport-switch')?.addEventListener('click',()=>switchAntigravityTransport($('agy-transport-switch').dataset.targetMode));

document.addEventListener('keydown',event=>{
  if(event.key==='Escape'&&!$('settings-panel').hidden){closeSettings();$('settings-toggle').focus()}
});

const dismissSettingsIfOutside=event=>{
  const panel=$('settings-panel');
  if(!panel||panel.hidden)return;
  const toggle=$('settings-toggle');
  if(panel===event?.target||panel.contains?.(event.target))return;
  if(toggle&&(toggle===event?.target||toggle.contains?.(event.target)))return;
  closeSettings();
  if(typeof consumePopoverDismissEvent==='function')consumePopoverDismissEvent(event);
  else{event?.preventDefault?.();event?.stopPropagation?.()}
  if(event?.type==='pointerdown'&&typeof armPopoverClickGuard==='function')armPopoverClickGuard(event)
};
document.addEventListener('pointerdown',dismissSettingsIfOutside,true);
document.addEventListener('click',dismissSettingsIfOutside,true);
