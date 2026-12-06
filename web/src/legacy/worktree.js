// Shared Worktree controls for the new-session picker, draft and session detail.

const WORKTREE_MODES={
  worktree:'使用 Git Worktree 立即并行',
  wait_main:'等待现有会话完成后，在本目录执行',
  direct:'直接在本目录立即并行'
};
const WORKTREE_PREFERENCES={worktree:'use_worktree',wait_main:'wait_main',direct:'direct_main'};
const WORKTREE_TRUST_LABEL='同时授权 Claude 信任本次新建的隔离目录';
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
  if(!choice.needsTrust)choice.trust=false;
  if(path&&!newFolder&&!choice.preflight&&!choice.pending&&!choice.error)refreshWorktreeChoice(choice);
  else renderWorktreeChoice(choice);
  return choice
}

function refreshWorktreeChoice(choice,{preserveDecision=false}={}){
  choice.cancelPreflight?.();
  const controller=worktreeAbortController();
  const baseRef=choice.baseRef;
  const previous=choice.preflight;
  const decision=preserveDecision?choice.result:null;
  choice.error='';
  choice.result=null;
  choice.pending=new Promise(resolve=>{
    const timer=setTimeout(async()=>{
      const timeout=setTimeout(()=>controller.abort(),12000);
      try{
        const preflight=await requestWorktreeJson('/api/worktrees/preflight',{
          cwd:choice.cwd,host:choice.host,base_ref:baseRef||null
        },controller.signal);
        if(choice.cancelPreflight!==cancel)return;
        choice.preflight=preflight;
        choice.baseRef=baseRef||preflight.current_branch||preflight.base_ref||'';
        if(!choice.manual)choice.enabled=!!preflight.default_enable_worktree;
        if(!choice.autoMergeManual)choice.autoMerge=preflight.default_auto_merge_on_complete??true;
        if(decision&&(!preflight.force_confirm_low_disk||(previous?.force_confirm_low_disk&&
          previous.estimated_checkout_bytes===preflight.estimated_checkout_bytes&&
          JSON.stringify(previous.confirm_reasons)===JSON.stringify(preflight.confirm_reasons))))choice.result=decision
      }catch(error){
        if(choice.cancelPreflight===cancel)choice.error=controller.signal?.aborted?'Git Worktree 预检超时':error.message
      }finally{
        clearTimeout(timeout);
        if(choice.cancelPreflight===cancel){
          choice.pending=null;
          choice.cancelPreflight=null;
          renderWorktreeChoice(choice)
        }
        resolve()
      }
    },220);
    function cancel(){
      clearTimeout(timer);
      controller.abort();
      choice.pending=null;
      choice.cancelPreflight=null;
      resolve()
    }
    choice.cancelPreflight=cancel
  });
  renderWorktreeChoice(choice)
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
    if(!value)choice.trust=false;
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
    const loading=worktreeNode('div','正在预检仓库和磁盘…','worktree-hint');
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
    if(choice.needsTrust&&mode==='worktree'){
      const trust=worktreeCheck(WORKTREE_TRUST_LABEL,choice.trust,value=>{choice.trust=value});
      trust.input.dataset.wtControl='trust';
      box.append(trust.wrapper)
    }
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
  const trust=worktreeCheck(WORKTREE_TRUST_LABEL,choice.trust,value=>{choice.trust=value;parallel.disabled=!value});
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
    parallel.disabled=choice.needsTrust&&!choice.trust;
    const direct=action('direct','可能与活跃会话产生文件冲突','subtle-button worktree-danger');
    actions.append(...(promoting?[parallel]:[wait,parallel,direct]));
    body.replaceChildren(metrics,worktreeNode('div','Git 历史对象库与主仓共享，不重复复制。','worktree-hint'),reasons,occupancy);
    if(pf.force_confirm_low_disk)body.append(worktreeNode('div','当前触发低磁盘红线，仍需人工确认。','worktree-alert worktree-danger'));
    if(choice.needsTrust)body.append(trust.wrapper);
    if(!promoting)body.append(remember.wrapper);
    body.append(actions)
  },()=>{choice.dialog=null});
}

async function worktreeLaunchChoice(choice,forcedPreflight){
  if(!choice?.cwd)return {};
  if(choice.pending)await choice.pending;
  else if(!forcedPreflight&&choice.preflight&&!choice.newFolder&&(!choice.manual||choice.enabled)){
    refreshWorktreeChoice(choice,{preserveDecision:true});
    await choice.pending
  }
  if(choice.epoch!==worktreeEpoch())throw Error('连接的电脑已切换，请重试');
  if(forcedPreflight){
    choice.preflight=forcedPreflight;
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
  if(result.mode==='worktree'&&choice.needsTrust&&!choice.trust)throw Error('请先授权 Claude 信任本次创建的隔离目录');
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
  const statusKey=JSON.stringify([wt?.branch_name,wt?.base_ref,wt?.status,wt?.size_bytes,
    wt?.auto_merge?.state,wt?.auto_merge?.at,task.status,task.team?.status]);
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

function worktreeAutoMergeProgress(autoMerge,targetBranch){
  if(autoMerge.state==='queued'){
    const retries=autoMerge.retry_count>0&&autoMerge.max_retries>0
      ?'（已重试 '+autoMerge.retry_count+'/'+autoMerge.max_retries+' 次）':'';
    const line=worktreeNode('div','主干忙碌，已排队等待自动合回 '+targetBranch+retries,
      'worktree-alert worktree-lifecycle-neutral');
    line.setAttribute('role','status');
    return line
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

function worktreeDeployHandoff(state,handoff,targetBranch,deploySessionId){
  const branch=handoff.target_branch||targetBranch;
  const merged='已合回 '+branch;
  let message, tone;
  switch(handoff.state){
    case 'queued':
      message=merged+'，等待主干空闲后在主干目录自动部署';
      tone=' worktree-lifecycle-neutral';
      break;
    case 'started':
      message=merged+'，并在主干目录发起部署';
      tone=' worktree-auto-merge-success';
      break;
    case 'blocked':
      message=merged+'，主干部署交接受阻。'+(handoff.message||'请检查主仓状态。');
      tone='';
      break;
    default:
      return null
  }
  const line=worktreeNode('div','','worktree-alert worktree-deploy-handoff'+tone);
  const text=worktreeNode('div',message);
  text.setAttribute('role',handoff.state==='blocked'?'alert':'status');
  line.append(text);
  if(deploySessionId){
    const actions=worktreeNode('div','','worktree-actions');
    actions.append(worktreeButton('查看主干部署会话',()=>{
      if(worktreeStateCurrent(state)&&tasks.some(item=>item.session_id===deploySessionId))navigateToTask(deploySessionId)
    }));
    line.append(actions)
  }
  return line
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
  const handoff=wt?.managed_by_tower?(autoMerge?.deploy_handoff||wt.deploy_handoff):null;
  const postCommit=latestPostDeployCommit(
    wt?.deploy_handoff?.post_deploy_commit,
    handoff?.post_deploy_commit,
    task.post_deploy_commit,
  );
  const deployId=['started','blocked'].includes(handoff?.state)&&handoff.deploy_session_id;
  const deploySessionId=deployId&&tasks.some(item=>item.session_id===deployId)?deployId:null;
  const signature=JSON.stringify([wt,waiting,warning,detail,running,notice,busy,state.noticeError,autoMergeRequest?.checked,deploySessionId,postCommit]);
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
    const targetBranch=autoMerge?.target_branch||wt.meta?.default_target_branch||'原分支';
    const merging=autoMerge?.state==='merging';
    const merged=autoMerge?.state==='merged';
    const blocked=autoMerge?.state==='blocked';
    const inProgress=autoMerge?.state==='queued'||autoMerge?.state==='resolving_conflict';
    if(merging||merged){
      const result=worktreeNode('span',merging?'正在自动合回 '+targetBranch+'…':'已自动合回 '+targetBranch,
        'worktree-badge worktree-auto-merge-result'+(merged?' worktree-auto-merge-success':''));
      result.setAttribute('role','status');
      summary.append(result)
    }
    const manualMerge=()=>{
      const button=worktreeButton('合并回主仓',()=>runWorktreeAction(state,()=>openWorktreeMerge(state)));
      button.disabled=busy||running||merging||inProgress;
      if(running)button.title='请等待会话结束';
      else if(inProgress)button.title='请等待自动合回流程结束';
      return button
    };
    row.append(summary);
    const inactive=['creating','cleaned','orphaned'];
    const live=!inactive.includes(wt.status)&&!inactive.includes(status);
    if(live){
      const controls=worktreeNode('div','','worktree-actions');
      const diff=worktreeButton('查看 Diff',()=>openWorktreeDiff(state));
      controls.append(diff);
      if(wt.managed_by_tower){
        if(!blocked&&(merged||['active','ready_to_merge'].includes(status)))controls.append(manualMerge());
        const cleanup=worktreeButton('清理隔离目录',()=>runWorktreeAction(state,()=>removeSessionWorktree(state)));
        cleanup.disabled=busy||running||merging||inProgress;
        if(running)cleanup.title='请等待会话结束';
        else if(inProgress)cleanup.title='请等待自动合回流程结束';
        controls.append(cleanup);
        const toggle=worktreeCheck('完成后自动合回',autoMergeRequest?.checked??(wt.auto_merge_on_complete!==false),
          checked=>changeWorktreeAutoMerge(state,checked));
        toggle.wrapper.classList.add('worktree-auto-merge-toggle');
        toggle.input.disabled=!!autoMergeRequest;
        controls.append(toggle.wrapper)
      }
      row.append(controls)
    }
    bar.append(row);
    if(inProgress)bar.append(worktreeAutoMergeProgress(autoMerge,targetBranch));
    if(blocked&&live){
      const blocker=autoMerge.blocker||worktreeList(autoMerge.blockers)[0];
      const reason=autoMerge.message||WORKTREE_BLOCKERS[blocker]||'请检查主仓状态后手动合并。';
      const banner=worktreeNode('div','','worktree-alert worktree-auto-merge-blocked');
      const explanation=worktreeNode('div','自动合回 '+targetBranch+' 受阻。'+reason);
      explanation.setAttribute('role','alert');
      const conflicts=worktreeList(autoMerge.conflict_files);
      if(conflicts.length)explanation.append(worktreeConflictList(conflicts));
      const actions=worktreeNode('div','','worktree-actions');
      actions.append(manualMerge());
      banner.append(explanation,actions);
      bar.append(banner)
    }
    const deferred=wt.deferred_deploy;
    const newerRequest=deferred?.requested&&handoff?.state!=='queued'&&(deferred.at||0)>(handoff?.at||0);
    const deployNotice=!newerRequest&&handoff&&worktreeDeployHandoff(state,handoff,targetBranch,deploySessionId);
    if(deployNotice)bar.append(deployNotice);
    else if(newerRequest||(deferred?.requested&&!merged&&wt.status!=='merged')){
      const line=worktreeNode('div','已拦截隔离区直发，完成后将合回主干再触发部署',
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
    if(worktreeStateCurrent(state)&&error.status===409)await refresh()
  }finally{
    state.busy=false;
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
  state.noticeError=false;
  if(state.diskDialog)state.diskDialog=null;
  state.statusKey='';
  renderWorktreeDetail(target||state.task);
  renderList();
  await refresh()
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
  const data=await requestWorktreeJson(`/api/sessions/${worktreeSessionId(state)}/worktree/wait-cancel`,{});
  await refreshAfterWorktreeAction(state,data,'已取消排队。')
}

async function promoteWorktreeWait(state){
  const waiter=state.task.worktree_wait;
  const choice={
    needsTrust:worktreeUsesClaude(waiter.host||state.task.provider,state.task.team),trust:false,
    autoMerge:waiter.worktree_auto_merge
  };
  const showTrust=()=>worktreeActionDecision('授权 Claude 信任隔离目录',(body,choose)=>{
    const trust=worktreeCheck(WORKTREE_TRUST_LABEL,false,value=>{button.disabled=!value});
    const button=worktreeButton('使用 Worktree 立即并行',()=>choose(true),'send');
    button.disabled=true;
    body.append(trust.wrapper,button)
  });
  if(choice.needsTrust&&!await showTrust())return;
  choice.trust=choice.needsTrust;
  const payload={claude_trust_worktree:choice.trust,base_ref:waiter.base_ref||undefined};
  // Older wait responses omit this value. The server retains the stored launch choice in that case.
  if(typeof choice.autoMerge==='boolean')payload.worktree_auto_merge=choice.autoMerge;
  let data;
  // The server validates Claude trust and fresh disk usage before claiming the waiter.
  for(;;){
    if(!worktreeStateCurrent(state))return;
    try{
      data=await requestWorktreeJson(`/api/sessions/${worktreeSessionId(state)}/worktree/wait-promote`,payload);
      break
    }catch(error){
      if(error.status!==409)throw error;
      const code=worktreeErrorCode(error);
      if(code==='claude_worktree_trust_required'&&!payload.claude_trust_worktree){
        if(!await showTrust())return;
        payload.claude_trust_worktree=choice.needsTrust=choice.trust=true
      }else if(code==='worktree_disk_confirm_required'&&!payload.worktree_confirm_disk&&error.data.preflight){
        state.diskDialog=$('worktree-disk-confirm-modal');
        const decision=await showWorktreeDiskChoice(choice,error.data.preflight,true);
        if(!decision)return;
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
  const apply=worktreeButton('执行合并',merge,'send');
  const actions=worktreeNode('div','','modal-actions');
  actions.append(apply);
  body.replaceChildren(worktreeField('目标分支',target),worktreeField('合并模式',mode),
    result,commit.wrapper,messageField,cleanup.wrapper,actions);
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
      cleanup_after:cleanup.input.checked
    };
    merging=true;
    for(const control of [target,mode,commit.input,message,cleanup.input,closeButton])control.disabled=true;
    apply.textContent='正在合并…';
    updateApply();
    try{
      const data=await requestWorktreeJson(`/api/sessions/${worktreeSessionId(state)}/worktree/merge`,payload);
      const warnings=[data.cleanup?.ok===false?data.cleanup.error||'隔离目录清理失败':'',
        ...worktreeList(data.cleanup?.warnings)].filter(Boolean);
      if(worktreeStateCurrent(state))dialog.close();
      await refreshAfterWorktreeAction(state,data,(data.status==='cleaned'?'已合入并清理隔离目录。':'已合入主仓。')+(warnings.length?' '+warnings.join('；'):''))
    }catch(error){
      if(!dialog.open||!worktreeStateCurrent(state))return;
      preview=null;
      renderPreview({...error.data,error:error.message});
      actions.append(recheck)
    }finally{
      merging=false;
      for(const control of [target,mode,commit.input,message,cleanup.input,closeButton])control.disabled=false;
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
  const confirm=risks=>worktreeActionDecision(risks?'强制清理 Worktree':'清理隔离目录',(body,choose)=>{
    const options=worktreeCheck(branch?'同时删除临时分支 '+branch:'同时删除临时分支',!risks||risks.deleteBranch);
    body.append(worktreeNode('div',risks?'强制清理将丢失下面列出的改动。可保留临时分支以保留已有提交。':'清理会移除会话的隔离目录。','worktree-hint'));
    if(risks){
      const info=risks.info;
      const dirt=worktreeList(info.uncommitted_files),commits=worktreeList(info.unmerged_commits);
      body.append(worktreeNode('div','未提交文件 '+(info.uncommitted_count??dirt.length)+' 个，未合入且未推送的提交 '+(info.unmerged_count??commits.length)+' 个。','worktree-alert worktree-danger'));
      const list=worktreeNode('ul','','worktree-sessions');
      for(const file of dirt)list.append(worktreeNode('li',typeof file==='string'?file:file.path||'未知文件'));
      for(const commit of commits)list.append(worktreeNode('li',typeof commit==='string'?commit:
        [commit.commit?.slice(0,8),commit.subject].filter(Boolean).join(' · ')));
      for(const risk of worktreeList(info.risks))list.append(worktreeNode('li',typeof risk==='string'?risk:risk.message||risk.code||'其他清理风险'));
      if(info.operation_in_progress)list.append(worktreeNode('li','隔离目录有未完成的 Git 操作'));
      if(list.childNodes.length)body.append(list)
    }
    body.append(options.wrapper,
      worktreeButton(risks?'确认强制清理':'确认清理',()=>choose({force:!!risks,delete_branch:options.input.checked}),'subtle-button worktree-danger'))
  });
  const initial=await confirm(null);
  if(!initial||!worktreeStateCurrent(state))return;
  let data;
  try{
    data=await requestWorktreeJson(`/api/sessions/${worktreeSessionId(state)}/worktree/remove`,initial)
  }catch(error){
    if(error.status!==409||!error.data?.requires_force||!worktreeStateCurrent(state))throw error;
    const forced=await confirm({info:error.data,deleteBranch:initial.delete_branch});
    if(!forced||!worktreeStateCurrent(state))return;
    data=await requestWorktreeJson(`/api/sessions/${worktreeSessionId(state)}/worktree/remove`,forced)
  }
  await refreshAfterWorktreeAction(state,data,['已清理隔离目录。',...worktreeList(data.warnings)].join(' '))
}
