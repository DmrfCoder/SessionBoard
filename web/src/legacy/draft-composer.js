// Rendering a draft and its composer.

function renderDraft(){
  $('detail-head').hidden=false;
  $('composer-area').hidden=false;
  $('detail-title').textContent=draft.name+'-新会话';
  $('detail-status').textContent='草稿';
  $('detail-status').className='status';
  $('detail-id').replaceChildren(hostIcon(draft.host),document.createTextNode(draft.host==='claude'?'Claude':draft.host==='antigravity'?'Antigravity':'ChatGPT'));
  $('detail-usage').textContent='';
  $('open-app').hidden=true;
  $('copy-screen').hidden=true;
  renderDraftComposer()
}

function renderDraftComposer(){
  const send=$('send'),toggle=$('settings-toggle'),claude=draft.host==='claude',agy=draft.host==='antigravity',agyApp=agy&&!antigravityUsesCli(),configurable=claude||agy;
  document.body.classList.toggle('draft-claude',configurable);
  renderAntigravityTransportControl(agy);
  toggle.hidden=!configurable;
  toggle.disabled=draft.sending;
  toggle.title=agyApp?'当前为 App 原会话直连模式（沿用桌面端模型）；点击可切换为本机 Turbo CLI':configurable?'新会话的模型和思考深度，启动时生效':'';
  if(configurable){
    const models=agy?AGY_MODELS:CLAUDE_MODELS,efforts=agy?AGY_EFFORTS:CLAUDE_EFFORTS;
    $('settings-summary').textContent=agyApp?'App 原会话直连':((models.find(x=>x[0]===draft.model)||models[0])[1]+' · '+(efforts.find(x=>x[0]===draft.effort)||efforts[0])[1]);
    const model=$('model-select'),effort=$('effort-select');
    if(model.dataset.draft!==draft.host){
      model.replaceChildren(...models.map(([v,t])=>new Option(t,v)));
      effort.replaceChildren(...efforts.map(([v,t])=>new Option(t,v)));
      model.dataset.draft=effort.dataset.draft=draft.host;
      settingsSignature=''
    }
    model.value=draft.model;
    effort.value=draft.effort;
    model.disabled=effort.disabled=draft.sending||agyApp;
    model.title=effort.title=agyApp?'App 原会话直连模式沿用桌面端当前模型；切换为 Turbo CLI 后可按轮选择模型':''
  }else $('settings-panel').hidden=true;
  $('prompt').disabled=draft.sending;
  $('photo-picker').disabled=draft.sending;
  $('prompt').placeholder='输入新会话的第一条消息，可粘贴图片…';
  send.dataset.mode='send';
  send.classList.remove('stop-mode');
  send.disabled=draft.sending;
  send.textContent=draft.sending?'创建中…':'创建并发送';
  const state=$('followup-state');
  state.textContent=draft.error;
  state.classList.toggle('error',!!draft.error);
  if(typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.renderPermissionForDraft==='function')Tatai.approvals.renderPermissionForDraft(draft,{antigravityUsesCli:antigravityUsesCli()});
  syncSettingChips()
}
