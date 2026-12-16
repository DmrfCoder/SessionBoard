// Rendering a draft and its composer.

function renderDraft(){
  if(typeof renderDetailArchiveBinding==='function')renderDetailArchiveBinding(null);
  if(typeof renderWorktreeDetail==='function')renderWorktreeDetail(null);
  if(typeof cancelTitleEdit==='function')cancelTitleEdit(false);
  $('detail-head').hidden=false;
  $('composer-area').hidden=false;
  const draftTitle=(draft.name?draft.name+' · ':'')+'新会话';
  $('detail-title').textContent=draftTitle;
  $('detail-title').title='';
  if(typeof Tatai!=='undefined'&&Tatai.tabBadge&&typeof Tatai.tabBadge.setPageTitle==='function')Tatai.tabBadge.setPageTitle(draftTitle);
  if($('rename-task-inline'))$('rename-task-inline').hidden=true;
  $('detail-status').textContent='草稿';
  $('detail-status').className='status';
  $('detail-id').replaceChildren(hostIcon(draft.host),document.createTextNode(draft.host==='codex'?'ChatGPT':providerName(draft.host)));
  $('detail-usage').textContent='';
  $('detail-usage').title='';
  $('detail-usage').classList?.remove?.('is-live');
  if($('detail-context-usage'))$('detail-context-usage').hidden=true;
  if(typeof stopLiveTurnTimer==='function')stopLiveTurnTimer();
  $('open-app').hidden=true;
  $('copy-screen').hidden=true;
  if($('session-schedule-btn'))$('session-schedule-btn').hidden=true;
  if($('team-mode-btn'))$('team-mode-btn').hidden=true;
  if($('team-mention-menu'))$('team-mention-menu').hidden=true;
  if($('final-only-btn'))$('final-only-btn').hidden=true;
  if($('detail-more-wrap'))$('detail-more-wrap').hidden=true;
  renderDraftComposer()
}

function renderDraftComposer(){
  const send=$('send'),toggle=$('settings-toggle'),codex=draft.host==='codex',claude=draft.host==='claude',agy=draft.host==='antigravity',agyApp=agy&&!antigravityUsesCli(),trae=draft.host==='trae';
  const codexModels=codex&&typeof modelCatalog!=='undefined'&&Array.isArray(modelCatalog)&&modelCatalog.length>0;
  const configurable=claude||agy||codexModels;
  document.body.classList.toggle('draft-claude',configurable);
  renderAntigravityTransportControl(agy);
  toggle.hidden=!configurable;
  toggle.disabled=draft.sending;
  toggle.title=agyApp?'可在新建 Antigravity 桌面端会话时指定初始模型；思考深度由桌面端管理，也可切换为本机 Turbo CLI':configurable?'新会话的模型和思考深度，启动时生效':'';
  if(configurable){
    const model=$('model-select'),effort=$('effort-select');
    if(codexModels){
      const models=[['','默认模型'],...modelCatalog.map(x=>[x.id,x.name||x.id])];
      const chosenMeta=modelCatalog.find(x=>x.id===draft.model)||modelCatalog[0];
      const efforts=[['','自动'],...((chosenMeta?.efforts)||[]).map(x=>[x,x])];
      const modelSig='codex:'+modelCatalog.map(x=>x.id).join(',');
      if(model.dataset.draft!==modelSig){
        model.replaceChildren(...models.map(([v,t])=>new Option(t,v)));
        model.dataset.draft=modelSig;
        settingsSignature=''
      }
      const effortSig='codex:'+(chosenMeta?.id||'')+':'+efforts.map(x=>x[0]).join(',');
      if(effort.dataset.draft!==effortSig){
        effort.replaceChildren(...efforts.map(([v,t])=>new Option(t,v)));
        effort.dataset.draft=effortSig;
        if(draft.effort&&!efforts.some(x=>x[0]===draft.effort))draft.effort='';
        settingsSignature=''
      }
      $('settings-summary').textContent=(models.find(x=>x[0]===draft.model)||models[0])[1]+' · '+(efforts.find(x=>x[0]===draft.effort)||efforts[0])[1];
      model.value=draft.model;
      effort.value=draft.effort;
      model.disabled=effort.disabled=draft.sending;
      model.title=effort.title=''
    }else{
      const models=agy?AGY_MODELS:CLAUDE_MODELS,efforts=agy?AGY_EFFORTS:CLAUDE_EFFORTS;
      const modelLabel=(models.find(x=>x[0]===draft.model)||models[0])[1];
      $('settings-summary').textContent=agyApp?(draft.model?modelLabel+' · App 直连':'App 原会话直连'):(modelLabel+' · '+(efforts.find(x=>x[0]===draft.effort)||efforts[0])[1]);
      if(model.dataset.draft!==draft.host){
        model.replaceChildren(...models.map(([v,t])=>new Option(t,v)));
        effort.replaceChildren(...efforts.map(([v,t])=>new Option(t,v)));
        model.dataset.draft=effort.dataset.draft=draft.host;
        settingsSignature=''
      }
      model.value=draft.model;
      effort.value=draft.effort;
      // G12: Antigravity App draft unlocks initial model selection while keeping effort disabled.
      model.disabled=draft.sending;
      effort.disabled=draft.sending||agyApp;
      model.title=agyApp?'可在新建 Antigravity 桌面端会话时选择初始模型；思考深度由桌面端管理':'';
      effort.title=agyApp?'App 原会话直连模式下思考深度由桌面端管理；切换为 Turbo CLI 后可按轮调整':''
    }
  }else{
    $('settings-panel').hidden=true;
    if($('settings-backdrop'))$('settings-backdrop').hidden=true
  }
  $('prompt').disabled=draft.sending||trae;
  $('photo-picker').disabled=draft.sending||trae;
  $('prompt').placeholder=trae?'请在 TRAE IDE 中发起会话':'输入新会话的第一条消息，可粘贴图片…';
  send.dataset.mode='send';
  send.classList.remove('stop-mode');
  send.disabled=draft.sending||!!draft.checkingWorktree||trae;
  send.textContent=draft.sending?'创建中…':draft.checkingWorktree?'正在确认执行方式…':'创建并发送';
  const state=$('followup-state');
  state.textContent=draft.error;
  state.classList.toggle('error',!!draft.error);
  if($('retry-turn-btn'))$('retry-turn-btn').hidden=true;
  if($('carry-over-btn'))$('carry-over-btn').hidden=true;
  if($('queued-panel')){$('queued-panel').hidden=true;$('queued-panel').dataset.sig=''}
  if(draft.host==='team'&&typeof Tatai!=='undefined'&&Tatai.approvals?.hidePermissionControl)Tatai.approvals.hidePermissionControl();
  else if(typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.renderPermissionForDraft==='function')Tatai.approvals.renderPermissionForDraft(draft,{antigravityUsesCli:antigravityUsesCli()});
  syncSettingChips();
  const discard=$('draft-discard-btn');
  if(discard)discard.hidden=draft.sending||!!draft.completed||!!draft.discarded||
    (typeof isShareGuest==='function'&&isShareGuest());
  if(typeof renderSessionRefBar==='function')renderSessionRefBar();
  if(typeof syncActiveDraftState==='function')syncActiveDraftState()
}
