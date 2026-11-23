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

$('settings-backdrop')?.addEventListener('click',()=>closeSettings());

$('agy-transport-switch')?.addEventListener('click',()=>switchAntigravityTransport($('agy-transport-switch').dataset.targetMode));

document.addEventListener('keydown',event=>{
  if(event.key==='Escape'&&!$('settings-panel').hidden){closeSettings();$('settings-toggle').focus()}
});

document.addEventListener('pointerdown',event=>{
  const panel=$('settings-panel');
  if(!panel.hidden&&!panel.contains(event.target)&&!$('settings-toggle').contains(event.target))closeSettings()
});
