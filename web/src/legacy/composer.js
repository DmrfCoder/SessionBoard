// Composer per host: execution state text, Claude and Antigravity controls, stop and cancel.

function antigravityModelName(id){
  id=realModelId(id);
  if(!id)return '';
  const tiers={low:'低',medium:'中',high:'高',xhigh:'超高',max:'最大'},m=/^gemini-(\d+(?:\.\d+)?)(?:-([a-z0-9-]+))?$/i.exec(id);
  if(!m)return id==='auto'?'Auto':id==='pro'?'Gemini Pro':id==='flash'?'Gemini Flash':id;
  const parts=(m[2]||'').split('-').filter(Boolean),tier=parts.length>1&&tiers[parts.at(-1).toLowerCase()]?tiers[parts.pop().toLowerCase()]:'',fam=parts.map(w=>w[0].toUpperCase()+w.slice(1).toLowerCase()).join(' ');
  return 'Gemini '+m[1]+(fam?' '+fam:'')+(tier?' · '+tier:'')
}

function isStaleFollowup(task,f){
  return !!(f&&['failed','canceled','completed'].includes(f.status)&&!f.confirmation_pending&&Number.isFinite(f.updated_at)&&Math.max(Number(task?.prompt_at||0),task?.status==='completed'?Number(task?.last_activity_at||0)-2:0)>f.updated_at+2)
}

function antigravityStateText(task){
  const activeFollowup=isStaleFollowup(task,followup)?null:followup;
  if(questionGroups.length)return 'Antigravity 正在等待回答，请在问题框中选择或填写。';
  if(Number(task?.pending_approvals)>0)return uiText('approvals.waitingInBoard','{host} 正在等待你在上方审批卡中处理。',{host:'Antigravity'});
  if(task?.desktop_awaiting_question&&task?.status==='running')return 'Antigravity 正在桌面端等待你回答提问。';
  const appMode=!antigravityUsesCli();
  if(activeFollowup?.status==='waiting_session')return activeFollowup.notice||(appMode?'已排队：Antigravity 当前这一轮结束时自动在原会话继续。':'已排队：Antigravity 当前这一轮结束时立即通过 CLI 自动接力执行。');
  if(activeFollowup?.status==='waiting_relay')return activeFollowup.notice||'正在连接 Antigravity 桌面端桥接…';
  if(['starting','running'].includes(activeFollowup?.status))return appMode?'追问正在 Antigravity 桌面端原会话执行…':'追问正在通过本机 agy CLI 执行，回复会自动显示在上方。';
  if(activeFollowup?.status==='failed')return '上次追问：'+(activeFollowup.error||'失败');
  if(activeFollowup?.status==='canceled')return '已取消排队的追问。';
  if(task?.status==='running')return appMode?'Antigravity 正在执行：现在发送追问将自动排队，本轮结束时自动在原会话继续。':'Antigravity 正在执行：现在发送追问将自动排队，本轮结束时立即通过 CLI 接力执行。';
  if(activeFollowup?.notice)return activeFollowup.notice;
  if(appMode&&!antigravitySidecarConnected())return '首次使用请打开 Antigravity 桌面端 → 左侧 Automations 面板 → 启用「SessionBoard App Bridge」。';
  return '';
}

function claudeStateText(task){
  if(task?.provider==='antigravity')return antigravityStateText(task);
  const activeFollowup=isStaleFollowup(task,followup)?null:followup;
  if(questionGroups.length)return 'Claude 正在等待回答，请在问题框中选择或填写。';
  if(Number(task?.pending_approvals)>0)return uiText('approvals.waitingInBoard','{host} 正在等待你在上方审批卡中处理。',{host:'Claude'});
  if(task?.needs_approval)return 'Claude 正在等待你在桌面 App 中审批。';
  if(task?.needs_input&&task?.status==='running')return 'Claude 正在等待你在桌面 App 中处理。';
  if(activeFollowup?.status==='waiting_session')return activeFollowup.notice||'已排队：Claude 当前这一轮结束时立即通过 CLI 自动接力执行。';
  if(['starting','running'].includes(activeFollowup?.status))return '追问正在通过本机 Claude CLI 执行，回复会自动显示在上方。';
  if(activeFollowup?.status==='failed')return '上次追问：'+(activeFollowup.error||'失败');
  if(activeFollowup?.status==='canceled')return '已取消排队的追问。';
  if(task?.status==='running')return 'Claude 正在执行：现在发送追问将自动排队，本轮结束时立即通过 CLI 接力执行。';
  return activeFollowup?.notice||'';
}

function renderClaudeComposer(task,action){
  const provider=task?.provider||'codex',hostLabel=provider==='antigravity'?'Antigravity':provider==='claude'?'Claude':'Codex';
  const agyApp=provider==='antigravity'&&!antigravityUsesCli();
  const waiting=followup?.status==='waiting_session',relayWaiting=followup?.status==='waiting_relay',cliActive=['starting','running','needs_approval','waiting_relay'].includes(followup?.status);
  const blocked=busy||!task||cliActive||!!followup?.confirmation_pending;
  $('prompt').disabled=!task;
  $('photo-picker').disabled=!task;
  // Running with nothing typed: the button stops the turn; typing while native App runs turns it back into "发送" (queued auto-relay).
  const typed=!!String($('prompt').value||'').trim()||(typeof pendingPhotos!=='undefined'&&pendingPhotos.length>0),stopping=!!task?.stop_requested;
  const stoppable=(cliActive||(task?.status==='running'&&!waiting&&!typed));
  action.dataset.mode=waiting?'cancel':stoppable?'interrupt':'send';
  action.classList.toggle('stop-mode',waiting||stoppable);
  action.disabled=busy||(stoppable?(interruptBusy||stopping):(blocked&&!waiting));
  action.textContent=busy?'发送中…':waiting?'取消排队':stoppable?(interruptBusy||stopping?'正在停止…':'停止'):'发送';
  action.title=stoppable?'停止当前 '+hostLabel+' 任务；若桌面端正在执行，输入内容后此按钮可排队下一条追问':'';
  if(agyApp){
    $('prompt').placeholder=waiting?'追问已排队（当前轮结束自动在原会话继续），可先写下一条…':relayWaiting?'正在连接 Antigravity 桌面端桥接，可先写好下一条…':cliActive?'追问正在 Antigravity 桌面端原会话执行，可先写好下一条…':blocked&&task?'可先写好下一条，确认后再发送…':task?.status==='running'?'Antigravity 执行中，现在发送会自动排队并在本轮结束时自动在原会话继续…':'输入消息，直接在 Antigravity 桌面端原会话继续…';
  }else{
    $('prompt').placeholder=waiting?'追问已排队（当前轮结束即自动执行），可先写下一条…':cliActive?'本轮 CLI 正在执行，可先写好下一条…':blocked&&task?'可先写好下一条，确认后再发送…':task?.status==='running'?hostLabel+' 执行中，现在发送会自动排队并在本轮结束时立即接力…':'输入消息，直接通过本机 CLI 追问…';
  }
}

async function cancelQueued(){
  const id=selected;
  if(!id||busy)return;
  busy=true;
  showTask();
  try{
    const response=await fetch('/api/sessions/'+id+'/followup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({cancel:true})});
    const data=await readJson(response);
    if(!response.ok)throw Error(data.error||'取消失败')
  }catch(e){followup={...followup,notice:e.message}}finally{busy=false;await refreshFollowup();showTask()}
}

function renderComposer(task){
  if(draft&&!selected){renderDraftComposer();return}
  const trae=task?.provider==='trae',claude=task?.provider==='claude',agy=task?.provider==='antigravity';
  const appLink=claude?claudeAppLink(task):'';
  $('open-app').hidden=trae||agy||(claude&&!appLink);
  $('open-app').textContent=claude?'在 Claude 中打开 ↗':'在 Codex 中打开 ↗';
  if(claude&&appLink)$('open-app').href=appLink;
  const resumeCmd=localBoard()?(task?.resume_command||''):'';
  const copyScreenBtn=$('copy-screen');
  copyScreenBtn.hidden=!resumeCmd;
  if(resumeCmd){
    copyScreenBtn.dataset.cmd=resumeCmd;
    copyScreenBtn.title='复制本机终端续写命令：'+resumeCmd
  }
  $('detail-id').replaceChildren(hostIcon(task?.provider),document.createTextNode(' '+(task?.native_session_id||selected||'').slice(0,8)));
  if(trae){chosenModel='';chosenEffort=''}
  const cliRunning=['starting','running','needs_approval'].includes(followup?.status);
  const running=task?.status==='running'||cliRunning;
  const waiting=['waiting_relay','waiting_session'].includes(followup?.status);
  // Model/effort apply per turn, so they stay adjustable while a turn runs or is queued; the pick takes effect on the next message.
  const settingsLocked=busy||!task||!!followup?.confirmation_pending;
  const settingsHint=running||waiting?'（本轮执行中，调整将用于下一条消息）':'';
  $('prompt').disabled=!task;
  $('photo-picker').disabled=!task;
  const action=$('send');
  const state=$('followup-state');
  const activeFollowup=isStaleFollowup(task,followup)?null:followup;
  const isFollowupError=activeFollowup?.status==='failed'&&!activeFollowup?.stopped;
  if(task?.status==='completed'&&!running&&interruptNotice.startsWith('已请求停止'))interruptNotice='';
  const stopNotice=interruptNotice;
  $('confirmation-review').hidden=!followup?.confirmation_pending;
  $('confirmation-review-text').textContent='请先查看上方 '+providerName(task?.provider)+' 对需求的复述。确认后才会执行原任务。';
  const hasUnifiedApprovals=typeof Tatai!=='undefined'&&!!Tatai.approvals?.hasPendingTickets?.(selected);
  $('approval').hidden=followup?.status!=='needs_approval'||hasUnifiedApprovals;
  $('approval-detail').textContent=followup?.approval?.detail||(providerName(task?.provider)+' 请求批准下一步操作');
  const attempt=currentApprovalAttempt();
  $('approve').disabled=$('decline').disabled=!!attempt?.busy;
  $('approve').textContent=attempt?.busy==='accept'?'提交中…':'批准一次';
  $('decline').textContent=attempt?.busy==='decline'?'提交中…':'拒绝';
  $('approval-error').hidden=!attempt?.error;
  $('approval-error').textContent=attempt?.error||'';
  $('approve').title='';
  renderSettings(task);
  renderAntigravityTransportControl(agy);
  if(trae){
    const active=busy||!task||task.status!=='completed'||running||waiting||!!followup?.confirmation_pending;
    action.dataset.mode=running?'interrupt':'send';
    action.classList.toggle('stop-mode',running);
    action.disabled=true;
    action.textContent=running?'停止':'发送';
    $('prompt').placeholder=running?'任务正在执行，请在 TRAE 原对话中操作…':'输入消息，继续追问…';
    $('model-select').disabled=true;
    $('effort-select').disabled=true;
    $('model-select').title=$('effort-select').title='';
    $('settings-panel').hidden=true;
    $('settings-toggle').hidden=true;
    $('settings-toggle').disabled=false;
    $('relay-state').textContent='TRAE：通过原对话 Hook 接入';
    $('relay-state').title='在 TRAE 原对话中执行追问；停止与模型切换请在 TRAE 内操作';
    $('relay-state').className='relay-state connected';
    state.className='followup-state';
    state.classList.toggle('error',isFollowupError);
    if(running)state.textContent='在 TRAE 原对话中执行追问；任务正在运行，停止、批准与模型切换请在 TRAE 内操作。';
    else if(activeFollowup?.status==='waiting_session')state.textContent='请求已登记，等待绑定的 TRAE 原对话领取；停止与模型切换请在 TRAE 内操作。';
    else state.textContent='在 TRAE 原对话中执行追问；停止与模型切换请在 TRAE 内操作。';
  }else if(claude||agy){
    const hostLabel=agy?'Antigravity':'Claude';
    if(agy&&!antigravityUsesCli()){
      const connected=antigravitySidecarConnected();
      $('settings-toggle').hidden=false;
      $('settings-toggle').disabled=false;
      $('settings-toggle').title='当前为 App 原会话直连模式（沿用桌面端模型）；点击可切换为本机 Turbo CLI';
      $('model-select').disabled=true;
      $('effort-select').disabled=true;
      $('model-select').title=$('effort-select').title='App 原会话直连模式沿用桌面端当前模型；切换为 Turbo CLI 后可按轮选择模型';
      $('relay-state').textContent=connected?'Antigravity · App 原会话直连就绪':'Antigravity · 需在 App 启用桥接';
      $('relay-state').title=connected?'追问与新建任务通过官方 Sidecar (agentapi) 直接在 Antigravity 桌面端原会话执行，沿用桌面端账号与订阅额度':'请打开 Antigravity 桌面端，在左侧 Automations 面板启用「SessionBoard App Bridge」';
      $('relay-state').className='relay-state '+(connected?'connected':'disconnected');
    }else{
      $('settings-toggle').hidden=false;
      $('settings-toggle').disabled=settingsLocked;
      $('settings-toggle').title='选择 CLI 追问使用的模型和思考深度，后续轮次自动沿用（Turbo 自动放行）'+settingsHint;
      $('model-select').disabled=settingsLocked;
      $('effort-select').disabled=settingsLocked;
      $('model-select').title=$('effort-select').title='';
      $('relay-state').textContent=hostLabel+' · Turbo CLI 就绪';
      $('relay-state').title='看板追问直接通过本机 CLI（Turbo 免审批模式）执行并合并到当前会话；回到桌面端继续提问时自动同步进展';
      $('relay-state').className='relay-state connected';
    }
    state.className='followup-state';
    state.classList.toggle('error',isFollowupError||stopNotice.startsWith('停止失败'));
    const hostStop=task?.stop_requested?('已请求停止：'+hostLabel+' 桌面会话做完当前这一步就会停下。'):stopNotice&&(task?.status==='running'||stopNotice.startsWith('停止失败'))?stopNotice:'';
    state.textContent=hostStop||(agy?antigravityStateText(task):claudeStateText(task));
    renderClaudeComposer(task,action);
  }else{
    $('settings-toggle').hidden=false;
    $('settings-toggle').disabled=settingsLocked||!modelCatalog.length;
    $('settings-toggle').title='选择 Codex 追问使用的模型和思考深度（Turbo 自动放行）'+settingsHint;
    $('model-select').disabled=settingsLocked||!modelCatalog.length;
    $('effort-select').disabled=settingsLocked||!modelCatalog.length;
    $('model-select').title=$('effort-select').title='';
    $('relay-state').textContent='Codex · Turbo CLI 就绪';
    $('relay-state').title='看板追问直接通过本机 Codex App Server（Turbo 免审批模式）执行；若桌面端正占用会话则自动无感分叉并合并展示';
    $('relay-state').className='relay-state connected';
    state.className='followup-state';
    state.classList.toggle('error',isFollowupError||stopNotice.startsWith('停止失败'));
    state.textContent=stopNotice||(
      Number(task?.pending_approvals)>0?uiText('approvals.waitingInBoard','{host} 正在等待你在上方审批卡中处理。',{host:'Codex'}):waiting?(activeFollowup?.notice||activeFollowup?.error||'已排队：Codex 当前这一轮结束时立即通过 App Server 自动接力执行。'):activeFollowup?.status==='failed'?((activeFollowup.stopped?'上次追问：':'上次追问失败：')+(activeFollowup.error||'未知错误')):['starting','running'].includes(activeFollowup?.status)?'追问正在通过本机 Codex App Server 执行，回复会自动显示在上方。':questionGroups.length?'Codex 正在等待回答，请在问题框中选择或填写。':task?.status==='running'?'Codex 正在执行：现在发送追问将自动排队，本轮结束时立即接力执行。':activeFollowup?.notice||'');
    renderClaudeComposer(task,action);
  }
  $('question-title').textContent=providerName(task?.provider)+' 正在等待你的回答';
  const confirmation=confirmationBySession.get(selected);
  $('confirm-before').checked=!!confirmation?.enabled;
  $('confirm-before').disabled=!task||!!confirmation?.loading;
  const preview=$('quote-preview');
  preview.hidden=!quote;
  $('quote-preview-text').textContent=quote?((quote.role==='user'?'使用者':providerName(task?.provider))+'：'+quote.text):'';
  if(typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.renderPermissionForTask==='function')Tatai.approvals.renderPermissionForTask(task,{antigravityUsesCli:antigravityUsesCli()});
  syncSettingChips();
}

async function interruptCurrent(){
  const id=selected,current=tasks.find(x=>x.session_id===id),turnId=current?.turn_id;
  if(!id||interruptBusy||busy)return;
  if(!turnId&&!hookQueuedProvider(current?.provider)&&!['starting','running'].includes(followup?.status)){interruptNotice='请刷新看板，获取当前运行轮次后再停止。';showTask();return}
  interruptBusy=true;
  interruptNotice='';
  showTask();
  try{
    const response=await fetch('/api/sessions/'+id+'/interrupt',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({turn_id:turnId})});
    const data=await readJson(response);
    if(!response.ok)throw Error(data.error||'停止失败');
    if(selected===id)interruptNotice=data.notice||'已请求停止，等待任务停下。';
    await refresh()
  }catch(e){if(selected===id)interruptNotice='停止失败：'+e.message}finally{interruptBusy=false;if(selected===id)showTask()}
}
