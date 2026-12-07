// Shared Worktree controls for the new-session picker, draft and session detail.

const WORKTREE_MODES={
  worktree:'使用 Git Worktree 立即并行',
  wait_main:'等待现有会话完成后，在本目录执行',
  direct:'直接在本目录立即并行'
};
const WORKTREE_PREFERENCES={worktree:'use_worktree',wait_main:'wait_main',direct:'direct_main'};
const WORKTREE_PREFLIGHT_TTL_MS=15000;
const worktreePreflights=new Map();
const WORKTREE_AUTO_MERGE_HINT='任务干净完成、主仓干净且无冲突时自动提交并合回，保留隔离目录以便继续追问';

function worktreeAbortController(){
  return typeof AbortController==='function'?new AbortController():{signal:undefined,abort(){}}
}

function worktreeNode(tag,text='',className=''){
  const node=document.createElement(tag);
  node.textContent=text;
  if(className)node.className=className;
  return node
}

function worktreeButton(label,run,className='subtle-button'){
  const button=worktreeNode('button',label,className);
  button.type='button';
  button.addEventListener('click',run);
  return button
}

function worktreeCheck(label,checked,change){
  const wrapper=worktreeNode('label','','worktree-check');
  const input=document.createElement('input');
  input.type='checkbox';
  input.checked=checked;
  if(change)input.addEventListener('change',()=>change(input.checked));
  wrapper.append(input,worktreeNode('span',label));
  return {wrapper,input}
}

function worktreeField(label,control){
  const field=worktreeNode('label',label,'worktree-field');
  field.append(control);
  return field
}

function worktreeEpoch(){
  return typeof currentComputerEpoch==='function'?currentComputerEpoch():''
}

function worktreeList(value){
  return Array.isArray(value)?value:[]
}

function worktreeBytes(value){
  if(typeof value!=='number'||!Number.isFinite(value)||value<0)return '未知';
  let unit=0;
  const units=['B','KiB','MiB','GiB','TiB','PiB'];
  while(value>=1024&&unit<units.length-1){value/=1024;unit++}
  return new Intl.NumberFormat('zh-CN',{maximumFractionDigits:unit?1:0}).format(value)+' '+units[unit]
}

function worktreeSessionList(sessions){
  const list=worktreeNode('ul','','worktree-sessions');
  for(const item of worktreeList(sessions)){
    const sid=typeof item==='string'?item:item?.session_id||item?.id;
    const session=tasks.find(task=>task.session_id===sid)||(typeof item==='object'&&item);
    const title=session?.custom_title||session?.title||sid||'未命名会话';
    const status=session?.status?taskStatusLabel(session):'状态未知';
    list.append(worktreeNode('li',title+' · '+status))
  }
  return list
}

function worktreeConflictList(files,limit=files.length){
  const list=worktreeNode('ul','','worktree-sessions');
  for(const file of files.slice(0,limit))list.append(worktreeNode('li','冲突文件 '+file));
  if(files.length>limit)list.append(worktreeNode('li','另有 '+(files.length-limit)+' 个冲突文件'));
  return list
}

function worktreePreference(preflight){
  if(preflight?.force_confirm_low_disk)return null;
  const pref=preflight?.repo_preference;
  return Object.keys(WORKTREE_PREFERENCES).find(mode=>WORKTREE_PREFERENCES[mode]===pref)||null
}

function worktreeNeedsDecision(preflight){
  return !!(preflight?.needs_disk_confirm||preflight?.force_confirm_low_disk)
}

function worktreeHasRisk(preflight){
  return worktreeNeedsDecision(preflight)||worktreeList(preflight?.confirm_reasons).length>0
}

function worktreeErrorCode(error){
  return error?.data?.code||error?.data?.error_code||error?.data?.error
}

function worktreeUsesClaude(host,team){
  return host==='claude'||(host==='team'&&team&&typeof teamUsesClaude==='function'&&teamUsesClaude(team))
}

function disposeWorktreeChoice(choice){
  choice?.cancelPreflight?.();
  if(choice?.dialog?.open)choice.dialog.close()
}

function updateWorktreeChoice(container,previous,{cwd,host,team=null,newFolder=false}){
  if(!container)return null;
  const path=cwd&&cwd!=='__chat__'?cwd:'',epoch=worktreeEpoch();
  const transport=host==='antigravity'&&antigravityUsesCli()?'cli':'';
  const key=JSON.stringify([path,host,transport,epoch,newFolder]);
  const choice=previous?.key===key?previous:{
    key,cwd:path,host,epoch,newFolder,enabled:null,baseRef:'',trust:false,autoMerge:true,autoMergeManual:false
  };
  if(choice!==previous)disposeWorktreeChoice(previous);
  choice.container=container;
  choice.needsTrust=choice.requiresTrust||worktreeUsesClaude(host,team);
  // Worktrees Tower creates for the user's own repo are trusted for Claude automatically.
  choice.trust=choice.needsTrust;
  if(path&&!newFolder&&!choice.preflight&&!choice.pending&&!choice.error){
    const cached=worktreePreflights.get(key);
    if(cached&&Date.now()-cached.at<WORKTREE_PREFLIGHT_TTL_MS){
      applyWorktreePreflight(choice,cached.preflight,'',cached.at);
      renderWorktreeChoice(choice)
    }else refreshWorktreeChoice(choice)
  }
  else renderWorktreeChoice(choice);
  return choice
}

function applyWorktreePreflight(choice,preflight,baseRef,at){
  choice.preflight=preflight;
  choice.preflightAt=at;
  choice.baseRef=baseRef||preflight.current_branch||preflight.base_ref||'';
  choice.preflightBaseRef=choice.baseRef;
  if(!choice.manual)choice.enabled=!!preflight.default_enable_worktree;
  if(!choice.autoMergeManual)choice.autoMerge=preflight.default_auto_merge_on_complete??true
}

function refreshWorktreeChoice(choice,{preserveDecision=false,immediate=false}={}){
  choice.cancelPreflight?.();
  const controller=worktreeAbortController();
  const baseRef=choice.baseRef,previous=choice.preflight;
  const decision=preserveDecision?choice.result:null;
  choice.error='';
  choice.result=null;
  let timer,timeout,resolve;
  const pending=new Promise(done=>{resolve=done});
  choice.pending=pending;
  function finish(){
    clearTimeout(timer);
    clearTimeout(timeout);
    if(choice.cancelPreflight===cancel){
      choice.pending=null;
      choice.cancelPreflight=null;
      choice.startPreflight=null;
      renderWorktreeChoice(choice)
    }
    resolve()
  }
  function cancel(){
    controller.abort();
    finish()
  }
  async function start(){
    clearTimeout(timer);
    choice.startPreflight=null;
    timeout=setTimeout(()=>controller.abort(),12000);
    try{
      const preflight=await requestWorktreeJson('/api/worktrees/preflight',{
        cwd:choice.cwd,host:choice.host,base_ref:baseRef||null
      },controller.signal);
      if(choice.cancelPreflight!==cancel||choice.epoch!==worktreeEpoch())return;
      if(controller.signal?.aborted)throw Error('Git Worktree 预检超时');
      const at=Date.now();
      applyWorktreePreflight(choice,preflight,baseRef,at);
      if(!baseRef||baseRef===preflight.current_branch){
        worktreePreflights.delete(choice.key);
        worktreePreflights.set(choice.key,{preflight,at});
        if(worktreePreflights.size>16)worktreePreflights.delete(worktreePreflights.keys().next().value)
      }
      if(decision&&(!preflight.force_confirm_low_disk||(previous?.force_confirm_low_disk&&
        previous.estimated_checkout_bytes===preflight.estimated_checkout_bytes&&
        JSON.stringify(previous.confirm_reasons)===JSON.stringify(preflight.confirm_reasons))))choice.result=decision
    }catch(error){
      if(choice.cancelPreflight===cancel)choice.error=controller.signal?.aborted?'Git Worktree 预检超时':error.message
    }finally{
      finish()
    }
  }
  choice.cancelPreflight=cancel;
  choice.startPreflight=start;
  renderWorktreeChoice(choice);
  if(immediate)void start();
  else timer=setTimeout(start,220);
  return pending
}

function worktreeAvailable(choice){
  return !!(choice?.preflight?.is_git_repo&&choice.preflight.host_support?.supported!==false&&choice.host!=='trae')
}

function renderWorktreeChoice(choice){
  const box=choice.container,pf=choice.preflight;
  if(!box)return;
  const focusKey=box.contains(document.activeElement)?document.activeElement.dataset.wtControl:'';
  box.replaceChildren();
  box.hidden=!choice.cwd;
  if(box.hidden)return;
  const supported=worktreeAvailable(choice);
  const enabled=supported&&choice.enabled;
  function toggle(value){
    choice.manual=true;
    choice.enabled=value;
    choice.result=null;
    renderWorktreeChoice(choice);
    if(value&&worktreeNeedsDecision(pf)&&!worktreePreference(pf))reviewRisk()
  }
  async function reviewRisk(){
    const result=await showWorktreeDiskChoice(choice,pf);
    if(result){choice.result=result;renderWorktreeChoice(choice)}
  }
  const check=worktreeCheck('启用 Git Worktree 隔离',enabled,toggle);
  check.input.disabled=!supported||!!choice.pending;
  check.input.dataset.wtControl='enable';
  box.append(check.wrapper);

  if(choice.newFolder){
    box.append(worktreeNode('div','请先选择已有的 Git 工作目录。','worktree-hint'))
  }else if(choice.pending){
    const loading=worktreeNode('div','预检仓库中…','worktree-hint is-optimistic-pending');
    loading.setAttribute('role','status');
    box.append(loading)
  }else if(choice.error){
    const retry=worktreeButton('重新预检',()=>refreshWorktreeChoice(choice));
    retry.dataset.wtControl='retry';
    box.append(worktreeNode('div','无法预检 Git Worktree。'+choice.error,'worktree-hint'),retry)
  }else if(!supported){
    box.append(worktreeNode('div',pf?.host_support?.reason||(choice.host==='trae'?'TRAE 支持查看已有 Worktree。':'所选目录不属于 Git 仓库。'),'worktree-hint'))
  }

  const active=worktreeList(pf?.active_main_sessions);
  const mode=choice.result?.mode||'worktree';
  if((!enabled||mode!=='worktree')&&pf?.main_concurrency_warning){
    const warning=worktreeNode('div',active.length?'主目录有 '+active.length+' 个活跃会话。':'主目录已有活跃会话。','worktree-alert');
    if(active.length)warning.append(worktreeSessionList(active));
    if(supported&&!choice.pending){
      const switchButton=worktreeButton('使用 Worktree 隔离',()=>toggle(true));
      switchButton.dataset.wtControl='switch';
      warning.append(switchButton)
    }
    box.append(warning)
  }
  if(enabled){
    const refs=worktreeList(pf.branches).map(branch=>typeof branch==='string'?branch:branch?.name).filter(Boolean);
    const select=document.createElement('select');
    for(const ref of new Set([choice.baseRef,...refs].filter(Boolean)))select.add(new Option(ref,ref));
    select.disabled=!!choice.pending;
    select.dataset.wtControl='base';
    select.addEventListener('change',()=>{choice.baseRef=select.value;refreshWorktreeChoice(choice)});
    if(select.options.length)box.append(worktreeField('基线分支',select));
    const autoMerge=worktreeCheck('完成后自动合回原分支',choice.autoMerge,value=>{
      choice.autoMerge=value;
      choice.autoMergeManual=true
    });
    autoMerge.input.dataset.wtControl='auto-merge';
    const autoMergeHint=worktreeNode('div',WORKTREE_AUTO_MERGE_HINT,'worktree-hint');
    autoMergeHint.id=box.id+'-auto-merge-hint';
    autoMerge.input.setAttribute('aria-describedby',autoMergeHint.id);
    const autoMergeField=worktreeNode('div','','worktree-auto-merge-choice');
    autoMergeField.append(autoMerge.wrapper,autoMergeHint);
    box.append(autoMergeField);
    if(pf.main_dirty)box.append(worktreeNode('div','主仓未提交改动不会被带入隔离区。','worktree-hint'));
    if(pf.host_support?.mode==='antigravity_app_guard')box.append(worktreeNode('div','Gemini App 桌面端免 CLI 隔离。自动启用路径注入与工具调用前主仓防误改护栏。','worktree-hint'));
    if(!choice.pending&&!choice.error&&worktreeHasRisk(pf)){
      const preference=worktreePreference(pf);
      const decided=choice.result?.mode||preference;
      const hint=choice.result?'本次选择 '+WORKTREE_MODES[decided]:decided?'将按仓库偏好执行 '+WORKTREE_MODES[decided]:'创建前需要确认预计磁盘占用。';
      const review=worktreeButton(decided?'更改执行方式':'查看磁盘风险',reviewRisk);
      review.dataset.wtControl='risk';
      box.append(worktreeNode('div',hint,'worktree-hint'),review)
    }
  }
  if(focusKey)box.querySelector('[data-wt-control="'+focusKey+'"]')?.focus()
}

function openWorktreeDialog(dialog){
  // Keep Escape inside the native modal and away from the board's other overlays.
  dialog.onkeydown=event=>{if(event.key==='Escape')event.stopPropagation()};
  dialog.showModal()
}

function worktreeDecision(dialog,render,onClose){
  return new Promise(resolve=>{
    let value=null;
    const choose=result=>{value=result;dialog.close()};
    dialog.addEventListener('close',()=>{onClose?.();resolve(value)},{once:true});
    render(choose);
    openWorktreeDialog(dialog)
  })
}

function showWorktreeDiskChoice(choice,pf,promoting=false){
  const dialog=$('worktree-disk-confirm-modal'),body=$('worktree-disk-body');
  const metrics=worktreeNode('dl','','worktree-metrics');
  const quota=pf.quota_bytes??pf.max_total_quota_bytes;
  const overQuota=(Number.isFinite(quota)&&pf.managed_total_bytes+pf.estimated_checkout_bytes>quota)||
    worktreeList(pf.confirm_reasons).some(reason=>String(reason).includes('配额'));
  for(const [label,value,danger] of [
    ['预计新增占用',worktreeBytes(pf.estimated_checkout_bytes)],
    ['待检出文件',Number.isFinite(pf.tracked_file_count)?new Intl.NumberFormat('zh-CN').format(pf.tracked_file_count)+' 个':'未知'],
    ['目标磁盘可用空间',worktreeBytes(pf.disk_free_bytes),pf.force_confirm_low_disk],
    ['托管 Worktree 已占用',worktreeBytes(pf.managed_total_bytes)+(Number.isFinite(quota)?' / '+worktreeBytes(quota):''),overQuota]
  ]){
    const entry=document.createElement('div');
    entry.append(worktreeNode('dt',label),worktreeNode('dd',value,danger?'worktree-danger':''));
    metrics.append(entry)
  }
  const reasons=worktreeNode('div','','worktree-reasons');
  for(const reason of worktreeList(pf.confirm_reasons))reasons.append(worktreeNode('span',reason,'worktree-badge worktree-badge-warning'));
  const active=worktreeList(pf.active_main_sessions);
  const occupancy=worktreeNode('div',active.length?'正在占用主目录的会话（'+active.length+'）':'当前没有会话占用主目录。','worktree-hint');
  if(active.length)occupancy.append(worktreeSessionList(active));
  const remember=worktreeCheck('对本仓库记住偏好',false);
  let parallel;
  const actions=worktreeNode('div','','worktree-choices');
  choice.dialog=dialog;
  return worktreeDecision(dialog,choose=>{
    function action(mode,caption,style){
      const button=worktreeButton(WORKTREE_MODES[mode],()=>choose({mode,remember:remember.input.checked,confirmed:mode==='worktree'}),style);
      button.append(worktreeNode('small',caption));
      return button
    }
    const wait=action('wait_main','推荐 · 零额外检出空间','send');
    parallel=action('worktree','创建独立工作目录',promoting?'send':'subtle-button');
    const direct=action('direct','可能与活跃会话产生文件冲突','subtle-button worktree-danger');
    actions.append(...(promoting?[parallel]:[wait,parallel,direct]));
    body.replaceChildren(metrics,worktreeNode('div','Git 历史对象库与主仓共享，不重复复制。','worktree-hint'),reasons,occupancy);
    if(pf.force_confirm_low_disk)body.append(worktreeNode('div','当前触发低磁盘红线，仍需人工确认。','worktree-alert worktree-danger'));
    if(!promoting)body.append(remember.wrapper);
    body.append(actions)
  },()=>{choice.dialog=null});
}

async function worktreeLaunchChoice(choice,forcedPreflight){
  if(!choice?.cwd)return {};
  if(choice.epoch!==worktreeEpoch())throw Error('连接的电脑已切换，请重试');
  if(!forcedPreflight){
    if(choice.pending){
      const pending=choice.pending;
      choice.startPreflight?.();
      await pending
    }else if(!choice.newFolder&&(!choice.manual||choice.enabled)&&
      (choice.error||choice.preflightBaseRef!==choice.baseRef||Date.now()-choice.preflightAt>=WORKTREE_PREFLIGHT_TTL_MS||!choice.preflightAt)){
      await refreshWorktreeChoice(choice,{preserveDecision:true,immediate:true})
    }
  }
  if(choice.epoch!==worktreeEpoch())throw Error('连接的电脑已切换，请重试');
  if(forcedPreflight){
    choice.cancelPreflight?.();
    choice.preflight=forcedPreflight;
    choice.preflightAt=0;
    if(!choice.autoMergeManual)choice.autoMerge=forcedPreflight.default_auto_merge_on_complete??true;
    choice.enabled=true;
    choice.result=null
  }
  if(!forcedPreflight&&choice.enabled&&choice.error)throw Error('请重新预检所选 Worktree 基线');
  if(!forcedPreflight&&(!worktreeAvailable(choice)||!choice.enabled)){
    return choice.preflight?.is_git_repo?{worktree_mode:'direct'}:{}
  }
  const pf=choice.preflight;
  const preference=worktreeHasRisk(pf)?worktreePreference(pf):null;
  let result=choice.result;
  if(!result){
    result=forcedPreflight||(worktreeNeedsDecision(pf)&&!preference)
      ?await showWorktreeDiskChoice(choice,pf)
      :{mode:preference||'worktree'};
    if(!result)return null;
    choice.result=result
  }
  return {
    worktree_mode:result.mode,worktree_base_ref:choice.baseRef||pf?.base_ref||undefined,
    ...(['worktree','wait_main'].includes(result.mode)?{worktree_auto_merge:Boolean(choice.autoMerge)}:{}),
    worktree_confirm_disk:!!result.confirmed,worktree_remember_pref:result.remember?WORKTREE_PREFERENCES[result.mode]:undefined,
    claude_trust_worktree:result.mode==='worktree'&&choice.trust
  }
}

const WORKTREE_STATUS_LABELS={
  creating:'正在创建',active:'可用',ready_to_merge:'待合入',merged:'已合入',
  abandoned:'已放弃',orphaned:'目录失联',cleaned:'已清理'
};
const WORKTREE_BLOCKERS={
  worktree_dirty:'隔离工作区有未提交改动或未完成的 Git 操作',
  worktree_branch_changed:'隔离目录已切换分支',
  main_repo_dirty:'主仓目标分支有未提交改动或未完成的 Git 操作',
  main_checkout_busy:'主目录当前有活跃会话，请等待其结束后再合并',
  invalid_target_branch:'请选择有效的本地目标分支',
  not_fast_forward:'分支已分叉，无法快进合并',
  target_checked_out_in_other_worktree:'目标分支已在其他 Worktree 检出',
  target_requires_checkout:'请先在主仓检出目标分支',
  unrelated_histories:'目标分支与隔离分支没有共同提交',
  merge_conflict:'合并预检发现冲突',
  worktree_session_running:'请等待会话结束后再合并',
  git_error:'Git 合并预检失败'
};
let worktreeDetailState=null;

function worktreeBranchBadge(branch,managed){
  const badge=worktreeNode('span','','worktree-badge worktree-badge-branch'+(managed?'':' worktree-badge-readonly'));
  badge.append(worktreeNode('span','wt '+branch,'worktree-badge-text'));
  badge.title=branch+(managed?' · 看板托管':' · 外部 Worktree（只读）');
  return badge
}

function worktreeRowBadges(task){
  const wt=task.worktree;
  const badges=[];
  if(wt&&wt.status!=='cleaned'){
    badges.push(worktreeBranchBadge(wt.branch_name||'分离 HEAD',wt.managed_by_tower))
  }
  if(task.worktree_wait?.status==='waiting'){
    badges.push(worktreeNode('span','等待主目录空闲','worktree-badge worktree-badge-warning'))
  }
  if(task.main_concurrency_warning){
    const badge=worktreeNode('span','主目录并发','worktree-badge worktree-badge-warning');
    badge.title='此目录还有其他会话正在运行';
    badges.push(badge)
  }
  return badges
}

function worktreeRowSignature(task){
  const wt=task.worktree;
  return JSON.stringify([wt?.status,wt?.branch_name,wt?.managed_by_tower,task.worktree_wait?.status,!!task.main_concurrency_warning])
}

function worktreeSessionId(state){
  if(!worktreeStateCurrent(state))throw Error('当前会话或连接的电脑已切换');
  return encodeURIComponent(state.task.session_id)
}

function worktreeStateCurrent(state){
  return worktreeDetailState===state&&state.epoch===worktreeEpoch()&&state.task.session_id===selected
}

function renderWorktreeDetail(task){
  const bar=$('worktree-detail');
  if(!bar)return;
  if(typeof isShareGuest==='function'&&isShareGuest())task=null;
  const epoch=worktreeEpoch();
  const id=task?.session_id;
  if(!task||!(task.worktree||task.worktree_wait||task.main_concurrency_warning||task.post_deploy_commit)){
    if(worktreeDetailState&&worktreeDetailState.task.session_id===id&&worktreeDetailState.epoch===epoch&&worktreeDetailState.notice){
      worktreeDetailState.task=task;
      drawWorktreeDetail(worktreeDetailState);
      return
    }
    closeWorktreeDetailDialogs();
    worktreeDetailState=null;
    bar.hidden=true;
    delete bar.dataset.waiting;
    bar.replaceChildren();
    return
  }
  if(worktreeDetailState?.task.session_id!==id||worktreeDetailState.epoch!==epoch){
    closeWorktreeDetailDialogs();
    worktreeDetailState={task,epoch,notice:'',busy:false,detail:null}
  }
  const state=worktreeDetailState;
  state.task=task;
  const wt=task.worktree;
  const statusKey=JSON.stringify([wt?.branch_name,wt?.base_ref,wt?.status,wt?.size_bytes,wt?.meta?.merged_head,
    wt?.auto_merge?.state,wt?.auto_merge?.at,wt?.deferred_deploy?.at,
    wt?.deploy_handoff?.state,wt?.deploy_handoff?.at,task.status,task.team?.status]);
  if(state.statusKey!==statusKey){
    state.statusKey=statusKey;
    state.detail=null;
    if(wt&&!['cleaned','orphaned','creating'].includes(wt.status))loadWorktreeStatus(state,statusKey)
  }
  drawWorktreeDetail(state)
}

function closeWorktreeDetailDialogs(){
  worktreeDetailState?.statusAbort?.abort();
  worktreeDetailState?.autoMergeRequest?.controller.abort();
  for(const id of ['worktree-diff-modal','worktree-merge-modal','worktree-action-modal']){
    const dialog=$(id);
    if(dialog?.open)dialog.close()
  }
  if(worktreeDetailState?.diskDialog?.open)worktreeDetailState.diskDialog.close()
}

async function loadWorktreeStatus(state,key){
  state.statusAbort?.abort();
  const controller=worktreeAbortController();
  state.statusAbort=controller;
  try{
    const data=await requestWorktreeJson(`/api/sessions/${worktreeSessionId(state)}/worktree/status`,undefined,controller.signal);
    if(!worktreeStateCurrent(state)||state.statusKey!==key||controller.signal?.aborted)return;
    state.detail=data.status_detail||(typeof data.status==='object'?data.status:data);
    drawWorktreeDetail(state)
  }catch(error){
    if(!controller.signal?.aborted&&worktreeStateCurrent(state)&&state.statusKey===key){
      state.detail=null;
      drawWorktreeDetail(state)
    }
  }
}

async function changeWorktreeAutoMerge(state,checked){
  if(state.autoMergeRequest||!worktreeStateCurrent(state))return;
  const controller=worktreeAbortController();
  state.autoMergeRequest={checked,controller};
  state.notice='';
  state.noticeError=false;
  drawWorktreeDetail(state);
  const timeout=setTimeout(()=>controller.abort(),20000);
  try{
    const data=await requestWorktreeJson(`/api/sessions/${worktreeSessionId(state)}/worktree/settings`,
      {auto_merge_on_complete:checked},controller.signal);
    if(!worktreeStateCurrent(state)||!state.task.worktree)return;
    const enabled=data.worktree?.auto_merge_on_complete;
    if(typeof enabled!=='boolean')throw Error('看板返回了无法识别的设置。');
    // The session feed may have delivered a newer Git state while the settings request was in flight.
    state.task.worktree.auto_merge_on_complete=enabled;
    const task=tasks.find(item=>item.session_id===state.task.session_id);
    if(task?.worktree)task.worktree.auto_merge_on_complete=enabled;
    state.notice=enabled?'已开启本会话的自动合回。':'已关闭本会话的自动合回。'
  }catch(error){
    if(!worktreeStateCurrent(state))return;
    state.notice=controller.signal?.aborted?'保存自动合回设置超时，请重试。':'保存自动合回设置失败。'+error.message;
    state.noticeError=true
  }finally{
    clearTimeout(timeout);
    state.autoMergeRequest=null;
    if(worktreeStateCurrent(state))drawWorktreeDetail(state)
  }
}

function worktreeBusyMergeReason(message,peer){
  const title=peer?.title&&'「'+peer.title+'」';
  return title&&!message.includes(title)?message+'（占用会话'+title+'）':message
}

function worktreeAutoMergeProgress(autoMerge,targetBranch,busyPeer,viewBusySession){
  if(autoMerge.state==='queued'){
    const retries=autoMerge.retry_count>0&&autoMerge.max_retries>0
      ?'（已重试 '+autoMerge.retry_count+'/'+autoMerge.max_retries+' 次）':'';
    const message=autoMerge.blocker==='main_repo_dirty'
      ?'主干目录有未提交改动，待主干干净后将自动合回 '+targetBranch
      :'主干忙碌，已排队等待自动合回 '+targetBranch+retries;
    const banner=worktreeNode('div','','worktree-alert worktree-lifecycle-neutral worktree-auto-merge-queued');
    const line=worktreeNode('div',worktreeBusyMergeReason(message,busyPeer));
    line.setAttribute('role','status');
    banner.append(line);
    if(viewBusySession){
      const actions=worktreeNode('div','','worktree-actions');
      actions.append(viewBusySession);
      banner.append(actions)
    }
    return banner
  }
  const attempt=autoMerge.attempt>0&&autoMerge.max_attempts>0
    ?'（第 '+autoMerge.attempt+'/'+autoMerge.max_attempts+' 次）':'';
  const line=worktreeNode('div','检测到与 '+targetBranch+' 冲突，已自动派发解冲突并复测'+attempt,
    'worktree-alert worktree-lifecycle-neutral');
  line.setAttribute('role','status');
  const files=worktreeList(autoMerge.conflict_files);
  if(files.length)line.append(worktreeConflictList(files,3));
  return line
}

function worktreeDeployBlockerText(message,deploySessionId){
  const text=message||'请检查主仓状态。';
  return deploySessionId?text:text.replace('请查看部署会话','请查看当前对话中的部署过程')
}

function worktreeDeployHandoff(state,handoff,targetBranch,deploySessionId,deployRunning,deployCompleted,disabledReason){
  const branch=handoff.target_branch||targetBranch;
  const merged='已合回 '+branch;
  let message, tone;
  switch(handoff.state){
    case 'queued':
      message=merged+'，等待主干空闲后在主干目录自动部署';
      tone=' worktree-lifecycle-neutral';
      break;
    case 'started':
      message=merged+(deployRunning?'，正在主干目录执行部署…':deployCompleted
        ?'，主干部署已完成':'，并在主干目录发起部署');
      tone=deployRunning?' worktree-lifecycle-neutral':' worktree-auto-merge-success';
      break;
    case 'blocked':
      message=merged+'，主干部署受阻。'+worktreeDeployBlockerText(handoff.message,deploySessionId);
      tone='';
      break;
    default:
      return null
  }
  const line=worktreeNode('div','','worktree-alert worktree-deploy-handoff'+tone);
  const text=worktreeNode('div',message);
  text.setAttribute('role',handoff.state==='blocked'?'alert':'status');
  line.append(text);
  if(deploySessionId||handoff.state==='blocked'){
    const actions=worktreeNode('div','','worktree-actions');
    if(handoff.state==='blocked'){
      const retry=worktreeButton('重试主干部署',()=>requestWorktreeDeploy(state,true));
      retry.disabled=state.busy||!!disabledReason;
      if(disabledReason)retry.title=disabledReason;
      actions.append(retry)
    }
    if(deploySessionId)actions.append(worktreeButton('查看主干部署会话',()=>{
      if(worktreeStateCurrent(state)&&tasks.some(item=>item.session_id===deploySessionId))navigateToTask(deploySessionId)
    }));
    line.append(actions)
  }
  return line
}

function worktreeIsMerged(wt,detail,autoMerge){
  if(!wt.managed_by_tower||detail?.has_uncommitted||detail?.has_unmerged_unpushed)return false;
  const mergedHead=wt.meta?.merged_head||autoMerge?.merged_head;
  if(mergedHead&&detail?.head_commit&&detail.head_commit!==mergedHead)return false;
  return wt.status==='merged'||autoMerge?.state==='merged'||
    (autoMerge?.state==='skipped'&&autoMerge.reason==='no_changes'&&!!(autoMerge.merged_commit||wt.meta?.merged_commit))||
    !!(wt.meta?.merged_commit&&mergedHead&&detail?.head_commit===mergedHead)
}

function requestWorktreeDeploy(state,isMerged){
  return runWorktreeAction(state,async()=>{
    state.progress=isMerged?'正在请求主分支部署…':'正在合回并请求主分支部署…';
    drawWorktreeDetail(state);
    const data=await requestWorktreeAction(state,'merge',{
      commit_dirty:true,cleanup_after:false,deploy_after_merge:true
    });
    await finishWorktreeMerge(state,data,true,isMerged)
  })
}

function latestPostDeployCommit(...items){
  let latest=null, latestAt=-Infinity;
  for(const item of items){
    if(!item)continue;
    const at=Number.isFinite(item.at)?item.at:-Infinity;
    if(!latest||at>latestAt){
      latest=item;
      latestAt=at
    }
  }
  return latest
}

function worktreePostDeployCommit(postCommit){
  const {state,branch,commit,message}=postCommit;
  let label, tone;
  switch(state){
    case 'committing':
      label='部署完成，正在自动全量提交主干…';
      tone=' worktree-lifecycle-neutral';
      break;
    case 'committed': {
      const shortCommit=commit?.slice(0,8);
      label=message||'已自动全量提交主干'+(branch?' '+branch:'')+'（'+(shortCommit?shortCommit+'，':'')+'未自动推送远端）';
      tone=' worktree-auto-merge-success';
      break
    }
    case 'blocked': {
      const blocker=postCommit.blocker||worktreeList(postCommit.blockers)[0];
      label='部署后自动提交受阻。'+(message||(blocker?'阻断原因为 '+blocker+'。':'请检查主仓状态。'));
      tone='';
      break
    }
    default:
      return null
  }
  const line=worktreeNode('div',label,'worktree-alert worktree-post-deploy-commit'+tone);
  line.setAttribute('role',state==='blocked'?'alert':'status');
  if(state==='blocked'){
    const paths=worktreeList(postCommit.flagged_files)
      .map(file=>typeof file==='string'?file:file?.path)
      .filter(path=>typeof path==='string'&&path);
    if(paths.length){
      const list=worktreeNode('ul','','worktree-sessions worktree-post-deploy-files');
      for(const path of paths)list.append(worktreeNode('li',path));
      line.append(list,worktreeNode('div','请补充 .gitignore 或清理上述文件，再手动提交。'))
    }
  }
  return line
}

function drawWorktreeDetail(state){
  const {task,detail,notice,busy,autoMergeRequest}=state;
  const waiting=task.worktree_wait,wt=task.worktree,warning=task.main_concurrency_warning;
  const bar=$('worktree-detail');
  const running=task.status==='running'||task.team?.status==='running';
  const autoMerge=wt?.managed_by_tower?wt.auto_merge:null;
  const handoff=wt?.managed_by_tower?(wt.deploy_handoff||autoMerge?.deploy_handoff):null;
  const deployRunning=task.worktree_deploy_running===true||wt?.deploy_running===true||handoff?.deploy_running===true;
  const deployCompleted=wt?.deploy_completed===true||handoff?.deploy_completed===true;
  const postCommit=latestPostDeployCommit(
    wt?.deploy_handoff?.post_deploy_commit,
    autoMerge?.deploy_handoff?.post_deploy_commit,
    task.post_deploy_commit,
  );
  const deployId=['started','blocked'].includes(handoff?.state)&&handoff.deploy_session_id;
  const deploySessionId=deployId&&tasks.some(item=>item.session_id===deployId)?deployId:null;
  const mergeBlocker=autoMerge?.blocker||worktreeList(autoMerge?.blockers)[0];
  const busyPeer=mergeBlocker==='main_checkout_busy'?worktreeList(autoMerge.busy_sessions)[0]:null;
  const busySessionId=busyPeer?.session_id&&busyPeer.session_id!==task.session_id&&
    tasks.some(item=>item.session_id===busyPeer.session_id)?busyPeer.session_id:null;
  const signature=JSON.stringify([wt,waiting,warning,detail,running,deployRunning,notice,busy,state.noticeError,state.progress,autoMergeRequest?.checked,deploySessionId,postCommit,busySessionId]);
  if(state.drawn===signature)return;
  state.drawn=signature;
  bar.replaceChildren();
  bar.dataset.waiting=String(['waiting','dispatching'].includes(waiting?.status)||
    (['cancelled','failed'].includes(waiting?.status)&&!running));
  if(waiting?.status==='waiting'||waiting?.status==='dispatching'){
    const banner=worktreeNode('div',waiting.status==='waiting'?'等待主目录空闲':'主目录已空闲，正在启动会话','worktree-alert');
    const blockers=worktreeList(waiting.waiting_for);
    if(blockers.length)banner.append(worktreeSessionList(blockers));
    if(waiting.status==='waiting'){
      const actions=worktreeNode('div','','worktree-actions');
      for(const [label,run] of [
        ['不等了，改用 Worktree 立即并行',()=>promoteWorktreeWait(state)],
        ['取消排队',()=>cancelWorktreeWait(state)]
      ]){
        const button=worktreeButton(label,()=>runWorktreeAction(state,run));
        button.disabled=busy;
        actions.append(button)
      }
      banner.append(actions)
    }
    bar.append(banner)
  }else if(waiting?.status==='cancelled'||waiting?.status==='failed'){
    bar.append(worktreeNode('div',waiting.status==='cancelled'?'已取消主目录排队':waiting.error_message||'排队会话启动失败','worktree-alert'))
  }
  if(waiting?.dirty_warning)bar.append(worktreeNode('div',
    typeof waiting.dirty_warning==='string'?waiting.dirty_warning:'主目录仍有前一会话留下的未提交改动，请先核对。','worktree-alert'));
  if(warning){
    const peers=warning.peer_count??worktreeList(warning.peers).length;
    bar.append(worktreeNode('div',peers?'主目录还有 '+peers+' 个会话正在并行执行。':'主目录存在并行会话。','worktree-alert'))
  }
  if(wt){
    const row=worktreeNode('div','','worktree-status');
    const summary=worktreeNode('div','','worktree-summary');
    const branch=detail?.branch_name||wt.branch_name||'分离 HEAD';
    const status=detail?.status||wt.status;
    const size=detail?.disk_bytes??wt.size_bytes;
    const bits=[wt.managed_by_tower?'看板托管':'外部 Worktree · 只读'];
    if(wt.base_ref||wt.base_commit)bits.push('基线 '+(wt.base_ref||wt.base_commit.slice(0,8)));
    if(Number.isFinite(size))bits.push((detail?.disk_bytes_estimated?'估算占用 ':'占用 ')+worktreeBytes(size));
    if(status)bits.push(WORKTREE_STATUS_LABELS[status]||status);
    if(detail?.has_uncommitted)bits.push('有未提交改动');
    summary.append(worktreeBranchBadge(branch,wt.managed_by_tower),worktreeNode('span',bits.join(' · '),'worktree-hint'));
    const isMerged=worktreeIsMerged(wt,detail,autoMerge);
    const targetBranch=(isMerged&&wt.meta?.merged_target)||autoMerge?.target_branch||handoff?.target_branch||
      wt.meta?.default_target_branch||'原分支';
    const merging=autoMerge?.state==='merging';
    const blocked=autoMerge?.state==='blocked';
    const inProgress=autoMerge?.state==='queued'||autoMerge?.state==='resolving_conflict';
    const disabledReason=handoff?.state==='queued'?'主干部署已排队，请等待部署结束':
      deployRunning?'主干部署正在运行，请等待部署结束':
      running?'请等待会话结束':merging||inProgress?'请等待自动合回流程结束':'';
    const lockAction=button=>{
      button.disabled=busy||!!disabledReason;
      if(disabledReason)button.title=disabledReason;
      return button
    };
    if(merging||isMerged){
      const result=worktreeNode('span',merging?'正在自动合回 '+targetBranch+'…':'已合回 '+targetBranch,
        'worktree-badge worktree-auto-merge-result'+(!merging&&isMerged?' worktree-auto-merge-success':''));
      result.setAttribute('role','status');
      summary.append(result)
    }
    const manualMerge=()=>lockAction(worktreeButton('合并回主仓',()=>runWorktreeAction(state,()=>openWorktreeMerge(state))));
    row.append(summary);
    const inactive=['creating','cleaned','orphaned'];
    const live=!inactive.includes(wt.status)&&!inactive.includes(status);
    if(live){
      const controls=worktreeNode('div','','worktree-actions');
      const diff=worktreeButton('查看 Diff',()=>openWorktreeDiff(state));
      controls.append(diff);
      if(wt.managed_by_tower){
        const canMerge=['active','ready_to_merge','merged'].includes(status);
        if(canMerge&&!blocked&&!isMerged)controls.append(manualMerge());
        if(canMerge||isMerged){
          const hasDeployed=handoff?.state==='started'||!!handoff?.deploy_session_id||
            worktreeList(wt.meta?.deploy_session_ids).length>0;
          const label=isMerged?(hasDeployed?'基于主分支重新部署':'基于主分支部署'):'合回并部署';
          controls.append(lockAction(worktreeButton(label,()=>requestWorktreeDeploy(state,isMerged))))
        }
        controls.append(lockAction(worktreeButton('清理隔离目录',()=>runWorktreeAction(state,()=>removeSessionWorktree(state)))));
        const toggle=worktreeCheck('完成后自动合回',autoMergeRequest?.checked??(wt.auto_merge_on_complete!==false),
          checked=>changeWorktreeAutoMerge(state,checked));
        toggle.wrapper.classList.add('worktree-auto-merge-toggle');
        toggle.input.disabled=!!autoMergeRequest;
        controls.append(toggle.wrapper)
      }
      row.append(controls)
    }
    bar.append(row);
    const viewBusySession=busySessionId&&worktreeButton('查看占用会话',()=>{
      if(worktreeStateCurrent(state)&&tasks.some(item=>item.session_id===busySessionId))select(busySessionId,true)
    },'subtle-button worktree-busy-session-button');
    if(inProgress)bar.append(worktreeAutoMergeProgress(autoMerge,targetBranch,busyPeer,viewBusySession));
    if(blocked&&live&&!isMerged){
      const reason=worktreeBusyMergeReason(
        autoMerge.message||WORKTREE_BLOCKERS[mergeBlocker]||'请检查主仓状态后手动合并。',busyPeer);
      const banner=worktreeNode('div','','worktree-alert worktree-auto-merge-blocked');
      const explanation=worktreeNode('div','自动合回 '+targetBranch+' 受阻。'+reason);
      explanation.setAttribute('role','alert');
      const conflicts=worktreeList(autoMerge.conflict_files);
      if(conflicts.length)explanation.append(worktreeConflictList(conflicts));
      const actions=worktreeNode('div','','worktree-actions');
      if(viewBusySession)actions.append(viewBusySession);
      actions.append(manualMerge());
      banner.append(explanation,actions);
      bar.append(banner)
    }
    const deferred=wt.deferred_deploy;
    const newerRequest=deferred?.requested&&!deployRunning&&handoff?.state!=='queued'&&(deferred.at||0)>(handoff?.at||0);
    const deployNotice=!newerRequest&&handoff&&
      worktreeDeployHandoff(state,handoff,targetBranch,deploySessionId,deployRunning,deployCompleted,disabledReason);
    if(deployNotice)bar.append(deployNotice);
    else if(newerRequest||(deferred?.requested&&!isMerged)){
      const intercepted=deferred.source==='guard_blocked'||(!deferred.source&&deferred.blocked_command);
      const message=intercepted?'已拦截隔离区直发，完成后将合回主干再触发部署'
        :'已登记主分支部署，本轮合回 '+targetBranch+' 后将基于主干自动部署';
      const line=worktreeNode('div',message,
        'worktree-alert worktree-lifecycle-neutral');
      line.setAttribute('role','status');
      bar.append(line)
    }
    if(wt.status==='cleaned'&&wt.gc?.reason){
      bar.append(worktreeNode('div','闲置副本已静默回收（改动已合入主干）','worktree-hint'))
    }
  }
  const commitNotice=postCommit&&worktreePostDeployCommit(postCommit);
  if(commitNotice)bar.append(commitNotice);
  if(state.progress){
    const progress=worktreeNode('div',state.progress,'worktree-hint is-action-busy');
    progress.setAttribute('role','status');
    bar.append(progress)
  }
  if(notice){
    const line=worktreeNode('div',notice,state.noticeError?'worktree-alert worktree-danger':'worktree-hint');
    line.setAttribute('role',state.noticeError?'alert':'status');
    bar.append(line)
  }
  bar.hidden=!bar.childNodes.length
}

async function runWorktreeAction(state,run){
  if(state.busy||!worktreeStateCurrent(state))return;
  state.busy=true;
  state.notice='';
  drawWorktreeDetail(state);
  try{
    await run()
  }catch(error){
    state.notice=error.message;
    state.noticeError=true;
    globalThis.Tatai?.toast?.show?.(state.notice,'error');
    if(worktreeStateCurrent(state)&&error.status===409)void refresh()
  }finally{
    state.busy=false;
    state.progress='';
    if(worktreeStateCurrent(state))drawWorktreeDetail(state)
  }
}

async function refreshAfterWorktreeAction(state,data,notice){
  if(!worktreeStateCurrent(state))return;
  const target=tasks.find(task=>task.session_id===state.task.session_id);
  const record=data.record||data.worktree;
  if(record&&target)target.worktree=record;
  if(data.worktree_wait&&target)target.worktree_wait=data.worktree_wait;
  state.notice=notice;
  state.progress='';
  state.noticeError=false;
  if(state.diskDialog)state.diskDialog=null;
  state.statusKey='';
  renderWorktreeDetail(target||state.task);
  renderList();
  void refresh()
}

async function requestWorktreeAction(state,action,payload){
  const controller=worktreeAbortController();
  const timeout=setTimeout(()=>controller.abort(),20000);
  try{
    return await requestWorktreeJson(`/api/sessions/${worktreeSessionId(state)}/worktree/${action}`,payload,controller.signal)
  }catch(error){
    if(controller.signal?.aborted)throw Error('请求超时，请刷新 Worktree 状态后重试');
    throw error
  }finally{
    clearTimeout(timeout)
  }
}

function worktreeActionDecision(title,render){
  const dialog=$('worktree-action-modal'),body=$('worktree-action-body');
  $('worktree-action-title').textContent=title;
  body.replaceChildren();
  return worktreeDecision(dialog,choose=>render(body,choose))
}

async function cancelWorktreeWait(state){
  const confirmed=await worktreeActionDecision('取消主目录排队',(body,choose)=>{
    body.append(worktreeNode('div','取消后，此会话将不再自动启动。','worktree-hint'),
      worktreeButton('取消排队',()=>choose(true),'subtle-button worktree-danger'))
  });
  if(!confirmed||!worktreeStateCurrent(state))return;
  state.progress='正在取消排队…';
  drawWorktreeDetail(state);
  const data=await requestWorktreeAction(state,'wait-cancel',{});
  await refreshAfterWorktreeAction(state,data,'已取消排队。')
}

async function promoteWorktreeWait(state){
  state.progress='正在切换到 Worktree 并行执行…';
  drawWorktreeDetail(state);
  const waiter=state.task.worktree_wait;
  const needsTrust=worktreeUsesClaude(waiter.host||state.task.provider,state.task.team);
  const choice={needsTrust,trust:needsTrust,autoMerge:waiter.worktree_auto_merge};
  const payload={claude_trust_worktree:choice.trust,base_ref:waiter.base_ref||undefined};
  // Older wait responses omit this value. The server retains the stored launch choice in that case.
  if(typeof choice.autoMerge==='boolean')payload.worktree_auto_merge=choice.autoMerge;
  let data;
  // The server validates Claude trust and fresh disk usage before claiming the waiter.
  for(;;){
    if(!worktreeStateCurrent(state))return;
    try{
      data=await requestWorktreeAction(state,'wait-promote',payload);
      break
    }catch(error){
      if(error.status!==409)throw error;
      const code=worktreeErrorCode(error);
      if(code==='claude_worktree_trust_required'&&!payload.claude_trust_worktree){
        payload.claude_trust_worktree=choice.needsTrust=choice.trust=true
      }else if(code==='worktree_disk_confirm_required'&&!payload.worktree_confirm_disk&&error.data.preflight){
        state.diskDialog=$('worktree-disk-confirm-modal');
        state.progress='等待确认 Worktree 磁盘占用';
        drawWorktreeDetail(state);
        const decision=await showWorktreeDiskChoice(choice,error.data.preflight,true);
        if(!decision)return;
        state.progress='正在切换到 Worktree 并行执行…';
        drawWorktreeDetail(state);
        payload.worktree_confirm_disk=true;
        payload.claude_trust_worktree=choice.trust;
        payload.base_ref=error.data.preflight.base_ref||payload.base_ref
      }else throw error
    }
  }
  await refreshAfterWorktreeAction(state,data,'已切换为 Worktree 并行执行。');
  if(worktreeStateCurrent(state)&&data.session_id!==state.task.session_id&&idPattern.test(data.session_id||''))navigateToTask(data.session_id,true)
}

function renderWorktreePatch(diff){
  const fragment=document.createDocumentFragment();
  if(!diff)return fragment;
  const lines=diff.split('\n');
  if(lines.at(-1)==='')lines.pop();
  for(const line of lines){
    let style='';
    if(/^(diff --git |index |--- |\+\+\+ |(?:new|deleted) file mode |Binary files )/.test(line))style='wt-meta';
    else if(line.startsWith('@@'))style='wt-hunk';
    else if(line.startsWith('+'))style='wt-add';
    else if(line.startsWith('-'))style='wt-del';
    fragment.append(worktreeNode('span',line+'\n',style))
  }
  return fragment
}

function openWorktreeDiff(state){
  const dialog=$('worktree-diff-modal');
  if(dialog.open||!worktreeStateCurrent(state))return;
  const commits=$('worktree-diff-commits'),files=$('worktree-diff-files');
  const code=$('worktree-diff-code'),notice=$('worktree-diff-notice');
  const labels={committed:'已提交',staged:'已暂存',unstaged:'工作区修改',untracked:'未追踪'};
  const buttons=[];
  let controller;
  async function load(file,selectedButton){
    controller?.abort();
    const request=worktreeAbortController();
    controller=request;
    for(const button of buttons)button.setAttribute('aria-current',String(button===selectedButton));
    notice.textContent='正在读取 Diff…';
    code.replaceChildren();
    try{
      const query=file?'?file='+encodeURIComponent(file):'';
      const result=await requestWorktreeJson(`/api/sessions/${worktreeSessionId(state)}/worktree/diff`+query,undefined,request.signal);
      if(request.signal?.aborted||!dialog.open||!worktreeStateCurrent(state))return;
      if(!selectedButton){
        commits.replaceChildren(...worktreeList(result.commits).map(item=>worktreeNode('li',
          [item.commit?.slice(0,8),item.subject].filter(Boolean).join(' · '))));
        if(!commits.childNodes.length)commits.append(worktreeNode('li','没有新增提交'));
        const groups=new Map();
        for(const item of worktreeList(result.files)){
          if(!item?.path)continue;
          if(!groups.has(item.path))groups.set(item.path,new Set());
          groups.get(item.path).add(labels[item.kind]||'已修改')
        }
        if(!buttons.length){
          const all=worktreeButton('全部改动',()=>load('',all));
          buttons.push(all);
          for(const [path,kinds] of groups){
            const button=worktreeButton(path,()=>load(path,button));
            button.append(worktreeNode('small',[...kinds].join(' · ')));
            buttons.push(button)
          }
          files.replaceChildren(...buttons);
          all.setAttribute('aria-current','true')
        }
      }
      const diff=typeof result.diff==='string'?result.diff:'';
      code.replaceChildren(renderWorktreePatch(diff));
      notice.textContent=result.truncated?'输出已截断。可选择单个文件查看该文件的 Diff。':diff?'':'没有可显示的文本差异。'
    }catch(error){
      if(!request.signal?.aborted&&dialog.open&&worktreeStateCurrent(state))notice.textContent=error.message
    }
  }
  commits.replaceChildren();
  commits.parentElement.open=false;
  files.replaceChildren();
  dialog.addEventListener('close',()=>controller?.abort(),{once:true});
  openWorktreeDialog(dialog);
  load('')
}

function finishWorktreeMerge(state,data,deployRequested,alreadyMerged=false){
  const record=data.record||data.worktree||state.task.worktree;
  if(record&&data.deploy_handoff)data={...data,record:{...record,deploy_handoff:data.deploy_handoff}};
  const handoff=data.deploy_handoff||record?.deploy_handoff||record?.auto_merge?.deploy_handoff;
  const warnings=[data.cleanup?.ok===false?data.cleanup.error||'隔离目录清理失败':'',
    ...worktreeList(data.cleanup?.warnings)].filter(Boolean);
  let notice=data.status==='cleaned'?'已合入并清理隔离目录。':alreadyMerged?'主分支已包含此次改动。':'已合入主仓。';
  if(deployRequested&&!handoff)notice+='暂未收到主分支部署交接状态。';
  return refreshAfterWorktreeAction(state,data,notice+(warnings.length?' '+warnings.join('；'):''))
}

function openWorktreeMerge(state){
  const dialog=$('worktree-merge-modal'),body=$('worktree-merge-body');
  const wt=state.task.worktree;
  const target=document.createElement('input');
  target.type='text';
  target.spellcheck=false;
  target.autocomplete='off';
  target.value=(wt.auto_merge?.state==='blocked'&&wt.auto_merge.target_branch)||wt.meta?.default_target_branch||'';
  target.placeholder='主仓默认目标分支';
  const mode=document.createElement('select');
  mode.replaceChildren(...[['auto','自动'],['ff-only','Fast-Forward'],['squash','Squash'],['merge','Merge']].map(([value,label])=>new Option(label,value)));
  mode.value='auto';
  const result=worktreeNode('div','','worktree-hint');
  result.setAttribute('role','status');
  const commit=worktreeCheck('先提交隔离区的未提交改动',false,updateApply);
  const message=document.createElement('input');
  message.type='text';
  message.placeholder='留空使用默认提交信息';
  const messageField=worktreeField('提交信息',message);
  const cleanup=worktreeCheck('合并后自动清理隔离目录与临时分支',true);
  const deploy=worktreeCheck('合回后立即基于主分支部署',Boolean(wt.deferred_deploy?.requested));
  deploy.wrapper.classList.add('worktree-deploy-option');
  const apply=worktreeButton('执行合并',merge,'send');
  const actions=worktreeNode('div','','modal-actions');
  actions.append(apply);
  body.replaceChildren(worktreeField('目标分支',target),worktreeField('合并模式',mode),
    result,commit.wrapper,messageField,cleanup.wrapper,deploy.wrapper,actions);
  const closeButton=dialog.querySelector('button[type="submit"]');
  let preview=null,controller=null,timer=null,merging=false;
  function updateApply(){
    const blockers=worktreeList(preview?.blockers);
    const commitFirst=blockers.length===1&&blockers[0]==='worktree_dirty'&&commit.input.checked&&!state.detail?.operation_in_progress;
    apply.disabled=merging||!preview||!(preview.can_merge||commitFirst);
    messageField.hidden=!commit.input.checked&&mode.value!=='squash'&&mode.value!=='merge'
  }
  function renderPreview(data){
    const blockers=worktreeList(data.blockers);
    const conflicts=worktreeList(data.conflict_files);
    result.classList.toggle('worktree-alert',blockers.length>0||conflicts.length>0);
    result.replaceChildren(worktreeNode('div',data.error||
      (data.can_merge?(data.already_merged?'目标分支已包含这些提交。':'合并预检通过。'):'合并预检发现阻塞项。')));
    if(data.target_branch)result.append(worktreeNode('div','目标分支 '+data.target_branch+(data.can_fast_forward?' · 可快进':'')));
    if(blockers.length||conflicts.length){
      const items=worktreeNode('ul','','worktree-sessions');
      for(const blocker of blockers)items.append(worktreeNode('li',WORKTREE_BLOCKERS[blocker]||blocker));
      for(const file of conflicts)items.append(worktreeNode('li','冲突文件 '+file));
      result.append(items)
    }
    if(blockers.includes('worktree_dirty'))result.append(worktreeNode('div','若先提交改动，执行时会重新预检最终提交。'));
    if(!target.value&&data.target_branch)target.placeholder=data.target_branch
  }
  function schedulePreview(delay){
    clearTimeout(timer);
    controller?.abort();
    preview=null;
    result.classList.remove('worktree-alert');
    result.textContent='正在预检合并冲突…';
    updateApply();
    timer=setTimeout(async()=>{
      const request=worktreeAbortController();
      controller=request;
      try{
        const data=await requestWorktreeJson(`/api/sessions/${worktreeSessionId(state)}/worktree/merge-preview`,
          {target_branch:target.value.trim()||null,mode:mode.value},request.signal);
        if(request.signal?.aborted||!dialog.open)return;
        preview=data;
        renderPreview(data)
      }catch(error){
        if(!request.signal?.aborted&&dialog.open)renderPreview({error:error.message,blockers:error.data?.blockers})
      }finally{
        if(!request.signal?.aborted&&dialog.open)updateApply()
      }
    },delay)
  }
  async function merge(){
    if(apply.disabled||!worktreeStateCurrent(state))return;
    const payload={
      target_branch:target.value.trim()||preview.target_branch||null,mode:mode.value,
      commit_dirty:commit.input.checked,commit_message:messageField.hidden?null:message.value.trim()||null,
      cleanup_after:cleanup.input.checked,deploy_after_merge:deploy.input.checked
    };
    merging=true;
    for(const control of [target,mode,commit.input,message,cleanup.input,deploy.input,closeButton])control.disabled=true;
    apply.textContent=payload.deploy_after_merge?'正在合回并请求主分支部署…':'正在合并…';
    updateApply();
    try{
      const data=await requestWorktreeJson(`/api/sessions/${worktreeSessionId(state)}/worktree/merge`,payload);
      if(worktreeStateCurrent(state))dialog.close();
      await finishWorktreeMerge(state,data,payload.deploy_after_merge)
    }catch(error){
      if(!dialog.open||!worktreeStateCurrent(state))return;
      preview=null;
      renderPreview({...error.data,error:error.message});
      actions.append(recheck)
    }finally{
      merging=false;
      for(const control of [target,mode,commit.input,message,cleanup.input,deploy.input,closeButton])control.disabled=false;
      apply.textContent='执行合并';
      updateApply()
    }
  }
  const recheck=worktreeButton('重新预检',()=>{recheck.remove();schedulePreview(0)});
  target.addEventListener('input',()=>{recheck.remove();schedulePreview(240)});
  mode.addEventListener('change',()=>{recheck.remove();schedulePreview(0)});
  dialog.oncancel=event=>{if(merging)event.preventDefault()};
  return new Promise(resolve=>{
    dialog.addEventListener('close',()=>{clearTimeout(timer);controller?.abort();resolve()},{once:true});
    openWorktreeDialog(dialog);
    schedulePreview(0)
  })
}

async function removeSessionWorktree(state){
  const branch=state.task.worktree.branch_name;
  const dialog=$('worktree-action-modal'),body=$('worktree-action-body'),title=$('worktree-action-title');
  const closeButton=dialog.querySelector('form[method="dialog"] button');
  let busy=false;
  let saved=null;
  function render(risks=null,deleteBranch=true){
    title.textContent=risks?'强制清理 Worktree':'清理隔离目录';
    const options=worktreeCheck(branch?'同时删除临时分支 '+branch:'同时删除临时分支',deleteBranch);
    body.replaceChildren(worktreeNode('div',risks?'强制清理将丢失下面列出的改动。可保留临时分支以保留已有提交。':'清理会移除会话的隔离目录。','worktree-hint'));
    if(risks){
      const dirt=worktreeList(risks.uncommitted_files),commits=worktreeList(risks.unmerged_commits);
      body.append(worktreeNode('div','未提交文件 '+(risks.uncommitted_count??dirt.length)+' 个，未合入且未推送的提交 '+(risks.unmerged_count??commits.length)+' 个。','worktree-alert worktree-danger'));
      const list=worktreeNode('ul','','worktree-sessions');
      for(const file of dirt)list.append(worktreeNode('li',typeof file==='string'?file:file.path||'未知文件'));
      for(const commit of commits)list.append(worktreeNode('li',typeof commit==='string'?commit:
        [commit.commit?.slice(0,8),commit.subject].filter(Boolean).join(' · ')));
      for(const risk of worktreeList(risks.risks))list.append(worktreeNode('li',typeof risk==='string'?risk:risk.message||risk.code||'其他清理风险'));
      if(risks.operation_in_progress)list.append(worktreeNode('li','隔离目录有未完成的 Git 操作'));
      if(list.childNodes.length)body.append(list)
    }
    const label=risks?'确认强制清理':'确认清理';
    const errorBox=worktreeNode('div','','worktree-alert worktree-danger');
    errorBox.hidden=true;
    errorBox.setAttribute('role','alert');
    const apply=worktreeButton(label,async()=>{
      if(busy||!worktreeStateCurrent(state))return;
      busy=true;
      const payload={force:!!risks,delete_branch:options.input.checked};
      state.progress='正在清理隔离目录…';
      drawWorktreeDetail(state);
      errorBox.hidden=true;
      apply.disabled=options.input.disabled=true;
      if(closeButton)closeButton.disabled=true;
      apply.classList.add('is-action-busy');
      apply.textContent='清理中…';
      try{
        saved=await requestWorktreeAction(state,'remove',payload);
        if(worktreeStateCurrent(state)&&dialog.open)dialog.close()
      }catch(error){
        if(worktreeStateCurrent(state)&&dialog.open){
          if(error.status===409&&error.data?.requires_force&&!risks){
            state.progress='等待确认强制清理';
            drawWorktreeDetail(state);
            render(error.data,payload.delete_branch)
          }else{
            errorBox.textContent=error.message;
            errorBox.hidden=false;
            globalThis.Tatai?.toast?.show?.(error.message,'error')
          }
        }else{
          globalThis.Tatai?.toast?.show?.(error.message,'error')
        }
      }finally{
        busy=false;
        if(state.progress==='正在清理隔离目录…')state.progress='';
        if(worktreeStateCurrent(state))drawWorktreeDetail(state);
        apply.disabled=options.input.disabled=false;
        if(closeButton)closeButton.disabled=false;
        apply.classList.remove?.('is-action-busy');
        apply.textContent=label
      }
    },'subtle-button worktree-danger');
    body.append(options.wrapper,errorBox,apply)
  }

  render();
  dialog.oncancel=event=>{if(busy)event.preventDefault()};
  await new Promise(resolve=>{
    dialog.addEventListener('close',()=>{dialog.oncancel=null;resolve()},{once:true});
    openWorktreeDialog(dialog)
  });
  if(saved)await refreshAfterWorktreeAction(state,saved,['已清理隔离目录。',...worktreeList(saved.warnings)].join(' '))
}
