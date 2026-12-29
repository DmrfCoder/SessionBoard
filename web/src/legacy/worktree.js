// Shared Worktree controls for the new-session picker, draft and session detail.

const WORKTREE_MODES={
  worktree:'使用 Git Worktree 立即并行',
  wait_main:'等待现有会话完成后，在本目录执行',
  direct:'直接在本目录执行'
};
const WORKTREE_PREFERENCES={worktree:'use_worktree',wait_main:'wait_main',direct:'direct_main'};
const WORKTREE_PREFLIGHT_TTL_MS=15000;
const worktreePreflights=new Map();
const WORKTREE_AUTO_MERGE_HINT='任务干净完成、主仓干净且无冲突时自动提交并合回，保留隔离目录以便继续追问';
const WORKTREE_READONLY_HINT='直接读主仓，免建隔离目录，禁止写文件，不阻塞主干合回与部署';
const WORKTREE_DIRECT_HINT='直接在主目录运行，不建隔离目录，可能与主干合回或其他会话冲突';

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
    key,cwd:path,host,epoch,newFolder,baseRef:'',trust:false,autoMerge:true,autoMergeManual:false,autoDeploy:true,autoDeployManual:false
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
  if(choice.manualMode==='readonly_main'&&preflight.supports_main_readonly===false)choice.manualMode='worktree';
  if(!choice.autoMergeManual)choice.autoMerge=preflight.default_auto_merge_on_complete??true;
  if(!choice.autoDeployManual)choice.autoDeploy=preflight.default_auto_deploy_after_merge??true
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
      if(decision&&(previous?.enforce_isolated_writes===false)===(preflight.enforce_isolated_writes===false)&&
        (!preflight.force_confirm_low_disk||(previous?.force_confirm_low_disk&&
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

function worktreeEnforcesIsolation(choice){
  return worktreeAvailable(choice)&&choice.preflight.enforce_isolated_writes!==false
}

function worktreeChoiceMode(choice){
  const pf=choice.preflight;
  if(worktreeAvailable(choice)){
    const enforced=worktreeEnforcesIsolation(choice);
    if(choice.manualMode&&(choice.manualMode!=='readonly_main'||enforced))return choice.manualMode;
    const preference=worktreePreference(pf);
    if(preference&&!pf.force_confirm_low_disk)return preference;
    if(enforced||pf.default_enable_worktree||preference)return 'worktree'
  }
  return pf?.is_git_repo?'direct':undefined
}

function renderWorktreeChoice(choice){
  const box=choice.container,pf=choice.preflight;
  if(!box)return;
  const focusKey=box.contains(document.activeElement)?document.activeElement.dataset.wtControl:'';
  box.replaceChildren();
  box.hidden=!choice.cwd;
  if(box.hidden)return;
  const supported=worktreeAvailable(choice);
  const enforced=worktreeEnforcesIsolation(choice);
  const launchMode=worktreeChoiceMode(choice);
  const enabled=launchMode==='worktree';
  function selectMode(mode){
    choice.manualMode=mode;
    choice.result=null;
    renderWorktreeChoice(choice);
    if(mode==='worktree'&&worktreeNeedsDecision(pf))reviewRisk()
  }
  async function reviewRisk(){
    const result=await showWorktreeDiskChoice(choice,pf);
    if(result){choice.result=result;renderWorktreeChoice(choice)}
  }
  if(enforced){
    const group=worktreeNode('div','','worktree-mode-options');
    group.setAttribute('role','radiogroup');
    group.setAttribute('aria-label','会话工作区模式');
    const groupName=(box.id||'draft-worktree')+'-mode';
    const hintId=groupName+'-hint';
    const hint=launchMode==='readonly_main'?WORKTREE_READONLY_HINT:launchMode==='direct'?WORKTREE_DIRECT_HINT:'';
    const options=[['worktree','隔离分支改码（默认）']];
    if(pf.supports_main_readonly!==false)options.push(['readonly_main','主仓只读问答（禁写）']);
    options.push(['direct','本次强制在主目录执行']);
    if(worktreePreference(pf)==='wait_main')options.push(['wait_main',WORKTREE_MODES.wait_main]);
    for(const [mode,label] of options){
      const option=worktreeNode('label','','worktree-mode-option');
      const input=document.createElement('input');
      input.type='radio';
      input.name=groupName;
      input.value=mode;
      input.checked=launchMode===mode;
      input.disabled=!!choice.pending;
      input.dataset.wtControl=mode;
      if(hint&&input.checked)input.setAttribute('aria-describedby',hintId);
      input.addEventListener('change',()=>{if(input.checked)selectMode(mode)});
      option.append(input,worktreeNode('span',label));
      group.append(option)
    }
    box.append(group);
    if(hint){
      const note=worktreeNode('div',hint,'worktree-hint');
      note.id=hintId;
      box.append(note)
    }
  }else{
    const check=worktreeCheck('启用 Git Worktree 隔离',enabled,value=>selectMode(value?'worktree':'direct'));
    check.input.disabled=!supported||!!choice.pending;
    check.input.dataset.wtControl='enable';
    box.append(check.wrapper)
  }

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
  if(launchMode!=='readonly_main'&&(!enabled||mode!=='worktree')&&pf?.main_concurrency_warning){
    const warning=worktreeNode('div',active.length?'主目录有 '+active.length+' 个活跃会话。':'主目录已有活跃会话。','worktree-alert');
    if(active.length)warning.append(worktreeSessionList(active));
    if(supported&&!choice.pending){
      const switchButton=worktreeButton('使用 Worktree 隔离',()=>selectMode('worktree'));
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
    const autoDeploy=worktreeCheck('合回后自动部署',choice.autoDeploy,value=>{
      choice.autoDeploy=value;
      choice.autoDeployManual=true
    });
    autoDeploy.input.dataset.wtControl='auto-deploy';
    box.append(autoMergeField,autoDeploy.wrapper);
    if(pf.main_dirty)box.append(worktreeNode('div','主仓未提交改动不会被带入隔离区。','worktree-hint'));
    if(pf.host_support?.mode==='antigravity_app_guard')box.append(worktreeNode('div','Gemini App 桌面端免 CLI 隔离。自动启用路径注入与工具调用前主仓防误改护栏。','worktree-hint'));
    if(!choice.pending&&!choice.error&&worktreeHasRisk(pf)){
      const decided=choice.result?.mode;
      const needsDecision=worktreeNeedsDecision(pf);
      const hint=decided?'本次选择 '+WORKTREE_MODES[decided]:needsDecision?'创建前需要确认预计磁盘占用。':'';
      const review=worktreeButton(decided?'更改执行方式':'查看磁盘风险',reviewRisk);
      review.dataset.wtControl='risk';
      if(hint)box.append(worktreeNode('div',hint,'worktree-hint'));
      box.append(review)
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
  const actions=worktreeNode('div','','worktree-choices');
  choice.dialog=dialog;
  return worktreeDecision(dialog,choose=>{
    function action(mode,caption,style,label=WORKTREE_MODES[mode]){
      const button=worktreeButton(label,()=>choose({mode,remember:remember.input.checked,confirmed:mode==='worktree'}),style);
      button.append(worktreeNode('small',caption));
      return button
    }
    if(!promoting)actions.append(active.length
      ?action('wait_main','推荐 · 零额外检出空间','send')
      :action('direct','推荐 · 立即启动，零额外检出空间','send'));
    actions.append(action('worktree','创建独立工作目录',promoting?'send':'subtle-button'));
    if(!promoting&&active.length)actions.append(action('direct','可能与活跃会话产生文件冲突',
      'subtle-button worktree-danger','强制在本目录立即执行'));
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
    }else if(!choice.newFolder&&(!choice.manualMode||choice.manualMode==='worktree')&&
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
    if(!choice.autoDeployManual)choice.autoDeploy=forcedPreflight.default_auto_deploy_after_merge??true;
    choice.result=null
  }
  const mode=worktreeChoiceMode(choice);
  if(!forcedPreflight&&mode!=='worktree'&&mode!=='wait_main'){
    return mode?{worktree_mode:mode}:{}
  }
  if(!forcedPreflight&&choice.error)throw Error('请重新预检所选 Worktree 基线');
  const pf=choice.preflight;
  const needsDecision=forcedPreflight||(mode==='worktree'&&worktreeNeedsDecision(pf));
  let result=choice.result;
  if(!result&&needsDecision){
    result=await showWorktreeDiskChoice(choice,pf);
    if(!result)return null;
    choice.result=result
  }
  result??={mode};
  if(result.remember){
    for(const [key,cached] of worktreePreflights){
      if(key===choice.key||(pf?.repo_root&&cached.preflight.repo_root===pf.repo_root))worktreePreflights.delete(key)
    }
  }
  return {
    worktree_mode:result.mode,worktree_base_ref:choice.baseRef||pf?.base_ref||undefined,
    ...(['worktree','wait_main'].includes(result.mode)?{
      worktree_auto_merge:Boolean(choice.autoMerge),worktree_auto_deploy:Boolean(choice.autoDeploy)
    }:{}),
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
  conflict_limit_reached:'已达到自动解冲突次数上限',
  restart_interrupted:'服务重启中断了合回',
  worktree_session_running:'请等待会话结束后再合并',
  git_error:'Git 合并预检失败'
};
const WORKTREE_GATE_BLOCKERS={
  gate_timeout:'终验超时或暂不可用',gate_rejected:'终验未通过',turn_paused:'本轮已暂停',turn_failed:'本轮执行失败'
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
  const auto=wt?.auto_merge;
  const badges=[];
  if(wt&&wt.status!=='cleaned'){
    badges.push(worktreeBranchBadge(wt.branch_name||'分离 HEAD',wt.managed_by_tower))
  }
  if(auto?.state==='blocked'&&['merge_conflict','conflict_limit_reached'].includes(auto.blocker)){
    const badge=worktreeNode('span','冲突受阻','worktree-badge worktree-badge-warning');
    badge.title=[auto.message||WORKTREE_BLOCKERS[auto.blocker],...worktreeList(auto.conflict_files)].join('\n');
    badges.push(badge)
  }else if(task.worktree_conflict_running===true||auto?.state==='conflict_returning'){
    badges.push(worktreeNode('span','解冲突中','worktree-badge worktree-badge-readonly worktree-badge-conflict-running'))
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
  if(task.is_repo_integrator===true)return worktreeIntegratorSubtitle(worktreeIntegratorInfo(task))
  const wt=task.worktree;
  const auto=wt?.auto_merge;
  return JSON.stringify([wt?.status,wt?.branch_name,wt?.managed_by_tower,task.worktree_wait?.status,!!task.main_concurrency_warning,
    auto?.state,auto?.blocker,auto?.message,auto?.conflict_files,task.worktree_conflict_running===true])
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
  if(typeof syncWorktreeConflictConversation==='function')syncWorktreeConflictConversation(task);
  if(typeof isShareGuest==='function'&&isShareGuest()&&task?.main_readonly!==true)task=null;
  const epoch=worktreeEpoch();
  const id=task?.session_id;
  if(!task||!(task.main_readonly===true||task.is_repo_integrator===true||task.worktree||task.worktree_wait||task.main_concurrency_warning||task.post_deploy_commit)){
    if(worktreeDetailState&&worktreeDetailState.task.session_id===id&&worktreeDetailState.epoch===epoch&&worktreeDetailState.notice){
      worktreeDetailState.task=task;
      drawWorktreeDetail(worktreeDetailState);
      return
    }
    closeWorktreeDetailDialogs();
    worktreeDetailState=null;
    bar.hidden=true;
    delete bar.dataset.waiting;
    delete bar.dataset.integrator;
    bar.replaceChildren();
    return
  }
  if(worktreeDetailState?.task.session_id!==id||worktreeDetailState.epoch!==epoch){
    closeWorktreeDetailDialogs();
    worktreeDetailState={task,epoch,notice:'',busy:false,detail:null}
  }
  const state=worktreeDetailState;
  state.task=task;
  if(task.main_readonly===true||task.is_repo_integrator===true){
    drawWorktreeDetail(state);
    return
  }
  const wt=task.worktree;
  if(state.worktreeId!==wt?.session_id){
    state.worktreeId=wt?.session_id;
    state.integrationJob=null
  }
  const job=wt?.latest_integration_job;
  rememberWorktreeIntegrationJob(state,job);
  const statusKey=JSON.stringify([wt?.session_id,wt?.branch_name,wt?.base_ref,wt?.status,wt?.size_bytes,wt?.meta?.merged_head,
    wt?.auto_merge?.state,wt?.auto_merge?.at,wt?.meta?.merged_at,wt?.deferred_deploy?.at,
    job?.job_id,job?.state,job?.updated_at,wt?.repo_lease?.holder_id,
    wt?.deploy_handoff?.state,wt?.deploy_handoff?.at,task.status,task.team?.status]);
  if(state.statusKey!==statusKey){
    state.statusKey=statusKey;
    state.detail=null;
    state.statusLease=undefined;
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
    const worktree=data.worktree||data;
    rememberWorktreeIntegrationJob(state,worktree.latest_integration_job);
    state.statusLease=worktree.repo_lease;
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
    state.noticeError=true;
    return
  }finally{
    clearTimeout(timeout);
    state.autoMergeRequest=null;
    if(worktreeStateCurrent(state))drawWorktreeDetail(state)
  }
  if(typeof showTask==='function'&&selected===state.task.session_id)showTask()
}

function worktreeBusyMergeReason(message,peer){
  const title=peer?.title&&'「'+peer.title+'」';
  return title&&!message.includes(title)?message+'（占用会话'+title+'）':message
}

function rememberWorktreeIntegrationJob(state,job){
  if(!job)return;
  const current=state.integrationJob;
  if(!current||job.created_at>current.created_at||
    (job.created_at===current.created_at&&job.updated_at>=current.updated_at))state.integrationJob=job
}

function worktreeJobMerged(job){
  return ['merged','deployed'].includes(job.state)||
    (job.state==='skipped'&&job.meta?.reason==='no_changes'&&!!job.merged_commit)
}

function worktreeBlockedDuration(blockedAt){
  if(!Number.isFinite(blockedAt)||blockedAt<=0)return '';
  const minutes=Math.max(0,Math.floor((Date.now()/1000-blockedAt)/60));
  return '已阻塞 '+(minutes>=60?Math.floor(minutes/60)+' 小时':minutes+' 分钟')
}

function worktreeAutoMergeProgress(autoMerge,targetBranch,busyPeer,viewBusySession){
  if(autoMerge.state==='queued'||autoMerge.state==='pending'){
    const retries=autoMerge.retry_count>0&&autoMerge.max_retries>0
      ?'（已重试 '+autoMerge.retry_count+'/'+autoMerge.max_retries+' 次）':'';
    const message=autoMerge.state==='pending'?autoMerge.message||'等待进入主干合回队列':autoMerge.blocker==='main_repo_dirty'
      ?'主干目录有未提交改动，待主干干净后将自动合回 '+targetBranch
      :(busyPeer||!autoMerge.job_id||autoMerge.blocker==='main_checkout_busy'?'主干忙碌，':'')+
        '已排队等待自动合回 '+targetBranch+retries;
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
  const message=autoMerge.state==='conflict_returning'
    ?'检测到合并冲突，已退回当前隔离会话解冲突（主干队列未阻塞）'
    :'检测到与 '+targetBranch+' 冲突，已自动派发解冲突并复测'+attempt;
  const line=worktreeNode('div',message,'worktree-alert worktree-lifecycle-neutral');
  line.setAttribute('role','status');
  const files=worktreeList(autoMerge.conflict_files);
  if(files.length)line.append(worktreeConflictList(files,3));
  return line
}

function worktreeBlockedIntegration(state,autoMerge,targetBranch,blocker,blockedDuration,busyPeer,
  viewBusySession,lockAction,manualMerge){
  const gateReason=Object.hasOwn(WORKTREE_GATE_BLOCKERS,blocker)?WORKTREE_GATE_BLOCKERS[blocker]:'';
  const reason=gateReason||autoMerge.message||WORKTREE_BLOCKERS[blocker]||'请检查主仓状态后手动合并。';
  const gateBlockedPause=['deterministic_gate_pause','orchestration_review_required'].includes(state.task.team?.checkpoint?.kind);
  const pausedCheckpoint=blocker==='turn_paused'&&(state.task.team?.status==='paused_checkpoint'||!!state.task.team?.checkpoint);
  const banner=worktreeNode('div','','worktree-alert worktree-auto-merge-blocked'+(pausedCheckpoint?' worktree-lifecycle-neutral':''));
  const text=pausedCheckpoint
    ?gateBlockedPause?'交付门禁受阻：'+(state.task.team?.checkpoint?.reason||'需补齐审查或修复阻塞项')+'。按卡点修复并重试后将恢复自动合回。':'本轮已暂停，暂缓自动合回 '+targetBranch+'。正在等待下方确认放行，放行并收尾后将恢复自动合回。'
    :'自动合回 '+targetBranch+' 受阻。'+worktreeBusyMergeReason(reason,busyPeer);
  const explanation=worktreeNode('div',text);
  explanation.setAttribute('role',pausedCheckpoint?'status':'alert');
  if(blockedDuration)explanation.append(worktreeNode('div',blockedDuration,'worktree-blocked-duration'));
  const conflicts=worktreeList(autoMerge.conflict_files);
  if(conflicts.length)explanation.append(worktreeConflictList(conflicts));
  if(blocker==='main_repo_dirty'){
    const files=worktreeList(autoMerge.dirty_files);
    const total=autoMerge.dirty_count??files.length;
    if(total>0){
      const list=worktreeNode('ul','','worktree-sessions worktree-dirty-files');
      const shown=files.slice(0,5);
      for(const file of shown)list.append(worktreeNode('li',file));
      if(total>shown.length&&shown.length)list.append(worktreeNode('li','另有 '+(total-shown.length)+' 个文件'));
      explanation.append(worktreeNode('div','主干有 '+total+' 个未提交文件'),list)
    }
  }
  const actions=worktreeNode('div','','worktree-actions worktree-integration-actions');
  if(viewBusySession)actions.append(viewBusySession);
  const actionButton=(label,run)=>lockAction(worktreeButton(label,run));
  const resolveConflict=['merge_conflict','conflict_limit_reached'].includes(blocker);
  if(autoMerge.job_id&&(gateReason||blocker==='main_repo_dirty'||resolveConflict)){
    const stashMain=blocker==='main_repo_dirty';
    const jobPayload={job_id:autoMerge.job_id};
    actions.append(resolveConflict?actionButton('让当前会话解冲突',()=>requestWorktreeIntegrationAction(state,'resolve-conflict',jobPayload)):
      actionButton(stashMain?'暂存主干改动并合回':'立即合回主干',()=>requestWorktreeIntegrationAction(state,'merge',{
        force:true,commit_dirty:true,cleanup_after:false,target_branch:autoMerge.target_branch,
        ...(stashMain?{stash_main:true}:{})
      })),actionButton('跳过本轮',()=>requestWorktreeIntegrationAction(state,'skip-integration',jobPayload)))
  }else actions.append(manualMerge());
  banner.append(explanation,actions);
  return banner
}

function requestWorktreeIntegrationAction(state,action,payload){
  return runWorktreeAction(state,async()=>{
    const merge=action==='merge';
    const resolve=action==='resolve-conflict';
    state.progress=merge?(payload.stash_main?'正在暂存主干改动并合回…':'正在合回主干…'):
      resolve?'正在派发当前会话解冲突…':'正在跳过本轮合回…';
    drawWorktreeDetail(state);
    const data=await requestWorktreeAction(state,action,payload);
    if(merge)await finishWorktreeMerge(state,data,false);
    else await refreshAfterWorktreeAction(state,data,resolve?'已派发当前隔离会话解冲突并复测。':'已跳过本轮自动合回。')
  })
}

function worktreeMergedTimestamp(wt,autoMerge,job){
  const raw=wt?.meta?.merged_at
    ||(autoMerge?.state==='merged'?autoMerge.at:null)
    ||(['merged','deployed'].includes(job?.state)?(job.merged_at||job.updated_at):null)
    ||(wt?.status==='merged'?wt.updated_at:null);
  const num=Number(raw);
  if(!Number.isFinite(num)||num<=0)return null;
  return num<1e12?num*1000:num;
}

function formatWorktreeMergedTime(ms){
  if(!Number.isFinite(ms)||ms<=0)return '';
  if(typeof formatMessageTime==='function'){
    const formatted=formatMessageTime(ms);
    if(formatted)return formatted;
  }
  const d=new Date(ms);
  if(!Number.isFinite(d.getTime()))return '';
  const pad=n=>String(n).padStart(2,'0');
  const now=new Date();
  const time=pad(d.getHours())+':'+pad(d.getMinutes());
  if(d.getFullYear()===now.getFullYear()&&d.getMonth()===now.getMonth()&&d.getDate()===now.getDate()){
    return '今天 '+time;
  }
  return pad(d.getMonth()+1)+'-'+pad(d.getDate())+' '+time;
}

function worktreeDeployBlockerText(message,deploySessionId){
  const text=message||'请检查主仓状态。';
  return deploySessionId?text:text.replace('请查看部署会话','请查看当前对话中的部署过程')
}

function worktreeDeployHandoff(state,handoff,targetBranch,deploySessionId,deployRunning,deployCompleted,disabledReason){
  if(handoff.integrator_session_id)return worktreeBatchHandoff(state,handoff);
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

function worktreeBatchName(seq){
  return seq?'第 '+seq+' 批':'本批'
}

function worktreeBatchSize(size){
  return Number.isInteger(size)&&size>=0?'（含 '+size+' 笔改动）':''
}

function worktreeBatchHandoff(state,handoff){
  const {deploy_callback:callback,deploy_terminal_notice:terminalNotice}=state.task.worktree||{};
  const currentCallback=callback&&(callback.batch_id??null)===(handoff.batch_id??null)?callback:null;
  const batch=worktreeBatchName(handoff.batch_seq);
  const labels={
    queued:'已合回主干 · 等待统一部署',
    started:'已合回主干 · 正在「集成与发布」'+batch+'统一部署'+worktreeBatchSize(handoff.batch_size),
    deferred_waiting:'已合回主干 · '+batch+'等待空闲安装',
    settled:'已合回并随'+batch+'发布上线',
    blocked:'代码已合回 · '+batch+'主干部署受阻',
    dismissed:'代码已合回 · '+batch+'部署受阻已解除',
  };
  const line=worktreeNode('div','','worktree-alert worktree-deploy-handoff '+
    (handoff.state==='settled'?'worktree-auto-merge-success':handoff.state==='blocked'?'':'worktree-lifecycle-neutral'));
  const batchState=currentCallback?.batch_state||handoff.state;
  const label=worktreeNode('div',Object.hasOwn(labels,batchState)?labels[batchState]:'代码已合回');
  label.setAttribute('role',handoff.state==='blocked'?'alert':'status');
  const actions=worktreeNode('div','','worktree-actions worktree-integration-actions');
  actions.append(worktreeButton('打开集成与发布',()=>{
    if(!worktreeStateCurrent(state))return;
    if(typeof openWorktreeBatch==='function')openWorktreeBatch(handoff.integrator_session_id,handoff.batch_id,handoff.batch_seq);
    else navigateToTask(handoff.integrator_session_id)
  }));
  line.append(label);
  if(currentCallback)appendWorktreeDeployCallback(state,label,currentCallback,actions);
  if(terminalNotice?.batch_id===handoff.batch_id&&terminalNotice?.summary){
    label.append(worktreeNode('div',terminalNotice.summary,'worktree-hint'))
  }
  line.append(actions);
  return line
}

function worktreeDeployCallbackLabel(callback){
  switch(callback.state){
    case 'armed': return callback.mode==='continue'?'完成后将自动唤醒继续':'完成后将自动汇报验收结果';
    case 'pending': return '当前回合结束后将自动回调';
    case 'dispatching': return '正在唤醒会话投递回执…';
    case 'dispatched': return '已向会话投递回调';
    case 'reported': return '已汇报部署结果';
    case 'canceled': return ['settled','blocked','dismissed'].includes(callback.batch_state)
      ?'已取消自动回调（未唤醒会话）':'已取消自动回调（完成后仅通知）';
    case 'failed': return '自动回调派发失败';
    case 'superseded': return '已由更新部署批次接替'+(callback.batch_state==='blocked'?' · 阻塞后续集成':'');
    case 'dismissed': return '部署受阻已解除';
    default: return '';
  }
}

function appendWorktreeDeployCallback(state,line,callback,actions){
  const label=worktreeDeployCallbackLabel(callback);
  if(label){
    const hint=worktreeNode('div',label,'worktree-hint');
    hint.setAttribute('role','status');
    line.append(hint)
  }
  for(const [allowed,action,text,notice] of [
    [callback.can_cancel,'cancel','取消自动回调','已取消自动回调'],
    [callback.can_restore,'restore','恢复自动回调','已恢复自动回调'],
    [callback.can_replay,'replay','补发回执给会话','已登记补发回执'],
  ]){
    if(!allowed)continue;
    const button=worktreeButton(text,()=>runWorktreeAction(state,async()=>{
      const payload={action};
      if(callback.batch_id)payload.batch_id=callback.batch_id;
      if(callback.batch_seq)payload.batch_seq=callback.batch_seq;
      const data=await requestWorktreeAction(state,'deploy-callback',payload);
      await refreshAfterWorktreeAction(state,data,notice)
    }));
    button.disabled=state.busy;
    actions.append(button)
  }
}

function worktreeIntegratorInfo(task){
  return task.integrator||{}
}

function worktreeBatchStage(batch){
  const state=batch.state||batch.event_state;
  if(batch.kind==='troubleshoot'||batch.batch_kind==='troubleshoot'){
    if(state==='started'||state==='running')return '排查中';
    if(state==='blocked')return '排查受阻';
    if(state==='settled'||state==='completed')return '排查已完成';
    return '排查已排队'
  }
  if(batch.dismissed)return '部署受阻已解除';
  if(state==='started'||state==='running')return '发布中';
  if(state==='blocked'&&batch.deferred_install?.status==='waiting')return '待空闲安装';
  if(state==='blocked')return '部署受阻';
  if(state==='settled'||state==='completed')return '已发布';
  return '等待部署'
}

function worktreeIntegratorSubtitle(info){
  const batch=info.active_batch||info.latest_batch;
  if(info.pending)return info.pending_kind==='troubleshoot'?'排查已排队':'主干部署已排队';
  const blockedBatch=worktreeBlockedBatch(info);
  if(info.status==='blocked'&&blockedBatch)return worktreeBatchName(blockedBatch.batch_seq)+worktreeBatchStage(blockedBatch);
  if(batch&&(info.status==='deploying'||info.status==='blocked')){
    if(batch.kind==='troubleshoot')return worktreeBatchStage(batch);
    const size=batch.batch_size??(batch.job_ids||batch.source_sessions)?.length;
    return worktreeBatchName(batch.batch_seq)+worktreeBatchStage(batch)+
      (info.status==='deploying'?worktreeBatchSize(size):'')
  }
  if(info.pending_merge_count||info.pending_deploy_count){
    return '待合回 '+(info.pending_merge_count??0)+' · 待部署 '+(info.pending_deploy_count??0)
  }
  return '空闲'+(info.last_deployed_commit?' · 已部署 '+String(info.last_deployed_commit).slice(0,8):'')
}

function worktreeBlockedBatch(info){
  const batch=info.latest_batch;
  return info.blocked_batch||(batch?.state==='blocked'&&!batch.dismissed?batch:null)
}

function worktreeErrorDetails(...errors){
  const detailsText=[...new Set(errors.filter(error=>typeof error==='string'&&error.trim()))].join('\n\n');
  if(!detailsText)return null;
  const details=worktreeNode('details','','worktree-change-details worktree-error-details');
  details.append(worktreeNode('summary','查看报错详情'),worktreeNode('pre',detailsText,'worktree-error-pre'));
  return details
}

function worktreeIntegratorQueueNotice(info){
  const blocker=info.queue_blocker;
  const queued=info.pending
    ?(info.pending_kind==='troubleshoot'?'排查已排队':'主干部署已排队')
    :'待部署等待主仓就绪';
  const labels={
    integration_in_progress:'正在合回主干',
    repo_lease_held:'主仓仍由其他任务占用',
    main_checkout_busy:'有会话正在使用主仓',
    main_operation_in_progress:'主仓有未完成的 Git 操作',
    main_repo_dirty:'主仓有未提交的改动',
  };
  const reason=blocker?.message||(Object.hasOwn(labels,blocker?.reason)?labels[blocker.reason]:'');
  const notice=worktreeNode('div','','worktree-alert worktree-integrator-notice'+(blocker?'':' worktree-lifecycle-neutral'));
  const status=worktreeNode('div',[queued,reason].filter(Boolean).join(' · '));
  status.setAttribute('role','status');
  notice.append(status);
  if(!blocker)return notice;
  if(blocker.operation)notice.append(worktreeNode('code',blocker.operation));
  const paths=worktreeList(blocker.dirty_files).map(file=>typeof file==='string'?file:file?.path).filter(Boolean);
  const sessions=worktreeList(blocker.busy_sessions).map(session=>typeof session==='string'?session:session?.title||session?.session_id).filter(Boolean);
  if(blocker.dirty_count>paths.length)notice.append(worktreeNode('div','共 '+blocker.dirty_count+' 个未提交的文件'));
  for(const entries of [paths,sessions]){
    if(!entries.length)continue;
    const list=worktreeNode('ul','','worktree-sessions');
    for(const entry of entries)list.append(worktreeNode('li',entry));
    notice.append(list)
  }
  return notice
}

function drawWorktreeIntegrator(state,bar){
  const info=worktreeIntegratorInfo(state.task),batch=info.active_batch||info.latest_batch;
  const blockedBatch=worktreeBlockedBatch(info),troubleshoot=info.latest_troubleshoot_batch;
  const blocked=info.status==='blocked',deploying=info.status==='deploying';
  const branch=info.target_branch||batch?.target_branch||info.events?.at(-1)?.target_branch;
  const lease=info.repo_lease;
  const activeLease=lease&&(!Number.isFinite(lease.expires_at)||lease.expires_at>Date.now()/1000);
  const signature=JSON.stringify([info.status,info.pending,info.pending_kind,info.queue_blocker,branch,
    info.pending_merge_count,info.pending_deploy_count,info.last_deployed_commit,
    batch?.batch_id,batch?.batch_seq,batch?.state,batch?.kind,batch?.dismissed,
    batch?.deferred_install?.status,batch?.message,blockedBatch,troubleshoot,
    activeLease&&lease.holder_kind,state.busy,state.notice,state.noticeError]);
  if(state.drawn===signature)return;
  state.drawn=signature;
  bar.hidden=false;
  delete bar.dataset.waiting;
  bar.dataset.integrator='true';
  const overview=worktreeNode('section','','worktree-integrator-overview');
  overview.setAttribute('aria-label','集成与发布总览');
  const head=worktreeNode('div','','worktree-integrator-head');
  head.append(worktreeNode('strong','集成与发布总览'));
  const action=(label,endpoint,payload,notice,{primary=false,cancel=false}={})=>{
    const button=worktreeButton(label,()=>runWorktreeAction(state,async()=>{
      const data=await requestWorktreeAction(state,endpoint,payload);
      await refreshAfterWorktreeAction(state,data,data.message||notice);
      if(worktreeStateCurrent(state)&&typeof refreshMessages==='function')void refreshMessages()
    }),primary?'subtle-button worktree-action-primary':'subtle-button');
    button.disabled=state.busy||(!cancel&&!!info.pending);
    return button
  };
  const deploy=(label,payload)=>action(label,'integrator-deploy',payload,'已提交主干部署请求。');
  if(!deploying&&!blocked){
    const actions=worktreeNode('div','','worktree-actions worktree-integration-actions');
    actions.append(deploy('立即部署主干',{}));
    head.append(actions)
  }
  const stats=worktreeNode('dl','','worktree-integrator-stats');
  for(const [label,value] of [
    ['目标分支',branch||'—'],
    ['待合回',String(info.pending_merge_count??'—')],
    ['待部署',String(info.pending_deploy_count??'—')],
    ['最新已部署提交',info.last_deployed_commit?String(info.last_deployed_commit).slice(0,8):'暂无'],
    ['当前租约',activeLease?(lease.holder_kind==='deploy'?'部署占用':'合回占用'):'空闲'],
    ['最近批次',batch?(batch.kind==='troubleshoot'?'':worktreeBatchName(batch.batch_seq))+worktreeBatchStage(batch):'暂无'],
  ]){
    const stat=worktreeNode('div');
    stat.append(worktreeNode('dt',label),worktreeNode('dd',value));
    stats.append(stat)
  }
  overview.append(head,stats);
  if(blocked){
    const target=blockedBatch?.batch_id?{batch_id:blockedBatch.batch_id}:{};
    const batchName=worktreeBatchName(blockedBatch?.batch_seq);
    const retryable=blockedBatch?.batch_id&&blockedBatch.kind!=='troubleshoot';
    const sync=blockedBatch?.pre_deploy_sync;
    const issue=worktreeNode('div','','worktree-alert worktree-integrator-notice');
    const reason=worktreeNode('div',blockedBatch?.message||sync?.message||
      (blockedBatch?.kind==='troubleshoot'?'排查受阻':'主干部署受阻'));
    reason.setAttribute('role','status');
    issue.append(reason);
    if(retryable&&troubleshoot?.state==='settled'&&
      (!troubleshoot.target_batch_id||troubleshoot.target_batch_id===blockedBatch.batch_id)){
      issue.append(worktreeNode('div','排查回合已完成，可重试'+batchName+'部署或解除受阻'))
    }
    const details=worktreeErrorDetails(blockedBatch?.error_detail,sync?.error_detail);
    if(details)issue.append(details);
    const actions=worktreeNode('div','','worktree-actions worktree-integration-actions');
    actions.append(action('让 Agent 排查并修复','integrator-troubleshoot',target,'已提交主仓排查请求。',{primary:true}));
    if(retryable){
      actions.append(deploy('重试'+batchName+'部署',target));
      if(sync?.state==='blocked')actions.append(deploy('仅本次跳过同步并部署',{...target,skip_remote_sync:true}));
    }
    actions.append(deploy('立即部署主干',{retry:false}),
      action('解除受阻','integrator-dismiss-blocker',target,'已解除部署受阻。'));
    issue.append(actions);
    overview.append(issue)
  }
  if(info.pending||(!deploying&&info.queue_blocker)){
    const queue=worktreeIntegratorQueueNotice(info);
    if(info.pending){
      const actions=worktreeNode('div','','worktree-actions worktree-integration-actions');
      actions.append(action('取消排队','integrator-cancel-queue',{},'已取消排队。',{cancel:true}));
      queue.append(actions)
    }
    overview.append(queue)
  }
  if(state.busy||state.notice){
    const hasError=!state.busy&&state.noticeError;
    const feedback=worktreeNode('div',state.busy?'正在提交请求…':state.notice,
      hasError?'worktree-alert worktree-danger':'worktree-hint');
    feedback.setAttribute('role',hasError?'alert':'status');
    overview.append(feedback)
  }
  bar.replaceChildren(overview)
}

function worktreeIsMerged(wt,detail,autoMerge,job){
  if(!wt.managed_by_tower||detail?.has_uncommitted||detail?.has_unmerged_unpushed)return false;
  if(autoMerge?.state==='skipped'&&autoMerge?.reason==='model_held')return false;
  if(job)return worktreeJobMerged(job)&&
    (!job.head_commit||!detail?.head_commit||job.head_commit===detail.head_commit);
  const mergedHead=wt.meta?.merged_head||autoMerge?.merged_head;
  if(mergedHead&&detail?.head_commit&&detail.head_commit!==mergedHead)return false;
  return wt.status==='merged'||(wt.status==='cleaned'&&!!wt.deploy_handoff?.integrator_session_id)||autoMerge?.state==='merged'||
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
      const pushStatus=postCommit.pushed===true?'已推送远端':'未自动推送远端';
      label=message||'已自动全量提交主干'+(branch?' '+branch:'')+'（'+(shortCommit?shortCommit+'，':'')+pushStatus+'）';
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
  const keepBottom=()=>{
    if(worktreeStateCurrent(state)&&typeof conversationScroller!=='undefined')conversationScroller?.keepBottomIfNear?.()
  };
  if(task.main_readonly===true){
    if(state.drawn==='readonly_main')return;
    state.drawn='readonly_main';
    delete bar.dataset.waiting;
    delete bar.dataset.integrator;
    bar.replaceChildren(worktreeNode('span','主仓只读问答（禁写）· 不阻塞主干集成',
      'worktree-badge worktree-badge-readonly worktree-main-readonly'));
    bar.hidden=false;
    keepBottom();
    return
  }
  if(task.is_repo_integrator===true){
    const previousDraw=state.drawn;
    drawWorktreeIntegrator(state,bar);
    if(state.drawn!==previousDraw)keepBottom();
    return
  }
  delete bar.dataset.integrator;
  const running=task.status==='running'||task.team?.status==='running';
  const job=wt?.managed_by_tower?state.integrationJob:null;
  const autoMerge=job?{...job.meta,...job}:wt?.managed_by_tower?wt.auto_merge:null;
  const previousHandoff=wt?.managed_by_tower&&(wt.deploy_handoff||wt.auto_merge?.deploy_handoff);
  const showDeploy=!job||(worktreeJobMerged(job)&&
    (!previousHandoff?.integration_job_id||previousHandoff.integration_job_id===job.job_id));
  const handoff=showDeploy?previousHandoff:null;
  const deployRunning=task.worktree_deploy_running===true||wt?.deploy_running===true||handoff?.deploy_running===true;
  const deployCompleted=wt?.deploy_completed===true||handoff?.deploy_completed===true;
  const postCommit=latestPostDeployCommit(
    showDeploy&&wt?.deploy_handoff?.post_deploy_commit,
    showDeploy&&wt?.auto_merge?.deploy_handoff?.post_deploy_commit,
    showDeploy&&task.post_deploy_commit,
  );
  const deployId=['started','blocked'].includes(handoff?.state)&&handoff.deploy_session_id;
  const deploySessionId=deployId&&tasks.some(item=>item.session_id===deployId)?deployId:null;
  const mergeBlocker=autoMerge?.blocker||worktreeList(autoMerge?.blockers)[0];
  const blocked=autoMerge?.state==='blocked'||
    (autoMerge?.state==='queued'&&autoMerge.job_id&&mergeBlocker==='main_repo_dirty');
  const lease=state.statusLease===undefined?wt?.repo_lease:state.statusLease;
  const activeLease=lease&&(!Number.isFinite(lease.expires_at)||lease.expires_at>Date.now()/1000)?lease:null;
  const leaseOwner=activeLease&&tasks.find(item=>item.session_id===activeLease.owner_session_id);
  const leasePeer=leaseOwner&&{session_id:leaseOwner.session_id,title:leaseOwner.custom_title||leaseOwner.title};
  const busyPeer=mergeBlocker==='main_checkout_busy'?worktreeList(autoMerge.busy_sessions)[0]||leasePeer:null;
  const visiblePeer=busyPeer||leasePeer;
  const busySessionId=visiblePeer?.visible!==false&&visiblePeer?.session_id&&visiblePeer.session_id!==task.session_id&&
    tasks.some(item=>item.session_id===visiblePeer.session_id)?visiblePeer.session_id:null;
  const blockedDuration=blocked?worktreeBlockedDuration(autoMerge.blocked_at):'';
  const deployWarningMessage=wt?.deploy_handoff_warning?.message?.trim();
  const deliveryBlockerMessage=(wt?.orchestration_delivery_blocker||wt?.meta?.orchestration_delivery_blocker||'').trim();
  const signature=JSON.stringify([wt,wt?.deploy_callback,wt?.deploy_terminal_notice,deployWarningMessage,deliveryBlockerMessage,waiting,warning,detail,job,activeLease,leasePeer,blockedDuration,running,deployRunning,
    notice,busy,state.noticeError,state.progress,autoMergeRequest?.checked,deploySessionId,postCommit,busySessionId]);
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
    const isMerged=worktreeIsMerged(wt,detail,autoMerge,job);
    if(status&&!(status==='merged'&&job&&!isMerged))bits.push(WORKTREE_STATUS_LABELS[status]||status);
    if(detail?.has_uncommitted)bits.push('有未提交改动');
    summary.title=bits.join(' · ');
    const inlineBits=[];
    if(!wt.managed_by_tower)inlineBits.push('外部 Worktree · 只读');
    if(!isMerged&&(wt.base_ref||wt.base_commit))inlineBits.push('基线 '+(wt.base_ref||wt.base_commit.slice(0,8)));
    if(status&&status!=='active'&&status!=='merged')inlineBits.push(WORKTREE_STATUS_LABELS[status]||status);
    if(detail?.has_uncommitted)inlineBits.push('有未提交改动');
    summary.append(worktreeBranchBadge(branch,wt.managed_by_tower));
    if(inlineBits.length)summary.append(worktreeNode('span',inlineBits.join(' · '),'worktree-hint'));
    const targetBranch=job?.target_branch||(isMerged&&wt.meta?.merged_target)||autoMerge?.target_branch||handoff?.target_branch||
      wt.meta?.default_target_branch||'原分支';
    const merging=autoMerge?.state==='merging';
    const inProgress=!blocked&&['pending','queued','resolving_conflict','conflict_returning'].includes(autoMerge?.state);
    const disabledReason=handoff?.state==='queued'?'主干部署已排队，请等待部署结束':
      deployRunning?'主干部署正在运行，请等待部署结束':
      running?'请等待会话结束':merging||inProgress?'请等待自动合回流程结束':'';
    const lockAction=button=>{
      button.disabled=busy||!!disabledReason;
      if(disabledReason)button.title=disabledReason;
      return button
    };
    if(merging||isMerged){
      const mergedMs=!merging&&isMerged?worktreeMergedTimestamp(wt,autoMerge,job):null;
      const mergedTimeText=mergedMs?formatWorktreeMergedTime(mergedMs):'';
      const label=merging
        ?'正在自动合回 '+targetBranch+'…'
        :'已合回 '+targetBranch+(job?.state==='deployed'?'，已部署':'')+(mergedTimeText?' · '+mergedTimeText:'');
      const result=worktreeNode('span',label,
        'worktree-badge worktree-auto-merge-result'+(!merging&&isMerged?' worktree-auto-merge-success':''));
      if(mergedMs){
        const d=new Date(mergedMs);
        if(Number.isFinite(d.getTime()))result.title='合回时间：'+d.toLocaleString('zh-CN',{hour12:false});
      }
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
        if((canMerge||isMerged)&&!(job&&blocked)&&!(handoff?.integrator_session_id&&isMerged)){
          const hasDeployed=handoff?.state==='started'||!!handoff?.deploy_session_id||
            worktreeList(wt.meta?.deploy_session_ids).length>0;
          const label=isMerged?(hasDeployed?'基于主分支重新部署':'基于主分支部署'):'合回并部署';
          controls.append(lockAction(worktreeButton(label,()=>requestWorktreeDeploy(state,isMerged))))
        }
        controls.append(lockAction(worktreeButton('清理隔离目录',()=>runWorktreeAction(state,()=>removeSessionWorktree(state)))));
        const toggle=worktreeCheck('完成后自动合回',autoMergeRequest?.checked??(wt.auto_merge_on_complete!==false),
          checked=>changeWorktreeAutoMerge(state,checked));
        toggle.wrapper.classList.add('worktree-auto-merge-toggle');
        toggle.wrapper.title='开启后允许模型在代码改动就绪时自动合回主干；纯预览、问答或要求暂缓时留在隔离分支';
        toggle.input.disabled=!!autoMergeRequest;
        controls.append(toggle.wrapper)
      }
      row.append(controls)
    }
    bar.append(row);
    const viewBusySession=busySessionId&&worktreeButton('查看占用会话',()=>{
      if(worktreeStateCurrent(state)&&tasks.some(item=>item.session_id===busySessionId))select(busySessionId,true)
    },'subtle-button worktree-busy-session-button');
    if(inProgress)bar.append(worktreeAutoMergeProgress(autoMerge,targetBranch,busyPeer,busyPeer&&viewBusySession));
    if(blocked&&live&&!isMerged){
      bar.append(worktreeBlockedIntegration(state,autoMerge,targetBranch,mergeBlocker,blockedDuration,busyPeer,
        busyPeer&&viewBusySession,lockAction,manualMerge))
    }
    if(activeLease){
      const operation=activeLease.holder_kind==='deploy'?'部署':activeLease.holder_kind?.includes('merge')?'合回':'仓库操作';
      const leaseBanner=worktreeNode('div','','worktree-alert worktree-lifecycle-neutral worktree-repo-lease');
      const text=worktreeNode('div',worktreeBusyMergeReason('主干正在执行'+operation,leasePeer));
      text.setAttribute('role','status');
      leaseBanner.append(text);
      if(!busyPeer&&viewBusySession){
        const actions=worktreeNode('div','','worktree-actions');
        actions.append(viewBusySession);
        leaseBanner.append(actions)
      }
      bar.append(leaseBanner)
    }
    const showHeld=autoMerge?.state==='skipped'&&autoMerge.reason==='model_held'&&!isMerged&&!notice;
    const showSkipped=autoMerge?.state==='skipped'&&mergeBlocker==='user_skipped'&&!notice;
    if(showHeld){
      const held=worktreeNode('div',autoMerge.message||'改动暂留隔离分支（本轮未触发合回）','worktree-hint');
      held.setAttribute('role','status');
      bar.append(held)
    }
    if(showSkipped){
      const skipped=worktreeNode('div',autoMerge.message||'已跳过本轮自动合回','worktree-hint');
      skipped.setAttribute('role','status');
      bar.append(skipped)
    }
    const stashNotice=worktreeStashNotice(autoMerge);
    if(stashNotice&&!notice?.includes(stashNotice)){
      const line=worktreeNode('div',stashNotice,'worktree-alert');
      line.setAttribute('role','status');
      bar.append(line)
    }
    const deferred=wt.deferred_deploy;
    const callback=wt.deploy_callback,terminalNotice=wt.deploy_terminal_notice;
    const newerRequest=deferred?.requested&&!deployRunning&&handoff?.state!=='queued'&&(deferred.at||0)>(handoff?.at||0);
    const deployNotice=!newerRequest&&handoff&&
      worktreeDeployHandoff(state,handoff,targetBranch,deploySessionId,deployRunning,deployCompleted,disabledReason);
    let callbackShown=deployNotice&&handoff.integrator_session_id&&
      (callback?.batch_id??null)===(handoff.batch_id??null);
    if(deployNotice)bar.append(deployNotice);
    if((!deployNotice&&!blocked&&(!job||worktreeJobMerged(job)||inProgress||merging)&&
      (newerRequest||(deferred?.requested&&!isMerged)))||
      (deferred?.requested&&callback&&!callback.batch_id&&!callbackShown)){
      const intercepted=deferred.source==='guard_blocked'||(!deferred.source&&deferred.blocked_command);
      const message=intercepted?'已拦截隔离区直发，完成后将合回主干再触发部署'
        :'已登记主分支部署，本轮合回 '+targetBranch+' 后将基于主干自动部署';
      const line=worktreeNode('div',message,
        'worktree-alert worktree-lifecycle-neutral');
      line.setAttribute('role','status');
      if(callback&&!callback.batch_id){
        const actions=worktreeNode('div','','worktree-actions worktree-integration-actions');
        appendWorktreeDeployCallback(state,line,callback,actions);
        if(actions.childNodes.length)line.append(actions);
        callbackShown=true
      }
      bar.append(line)
    }
    const terminalNoActionCallback=callback&&['dispatched','reported','dismissed'].includes(callback.state)&&
      !callback.can_cancel&&!callback.can_restore&&!callback.can_replay;
    if(callback&&!callbackShown&&!terminalNoActionCallback){
      const line=worktreeNode('div','','worktree-alert worktree-lifecycle-neutral');
      const actions=worktreeNode('div','','worktree-actions worktree-integration-actions');
      appendWorktreeDeployCallback(state,line,callback,actions);
      if(actions.childNodes.length)line.append(actions);
      if(line.childNodes.length)bar.append(line)
    }
    if(terminalNotice&&(!deployNotice||!handoff.integrator_session_id||handoff.batch_id!==terminalNotice.batch_id)){
      const blockedBatch=terminalNotice.batch_state==='blocked';
      const result=blockedBatch?'主干部署受阻 · 阻塞后续集成':'部署已结束';
      const line=worktreeNode('div',[worktreeBatchName(terminalNotice.batch_seq)+result,terminalNotice.summary]
        .filter(Boolean).join(' · '),'worktree-alert'+(blockedBatch?'':' worktree-lifecycle-neutral'));
      line.setAttribute('role',blockedBatch?'alert':'status');
      bar.append(line)
    }
    const alreadyShown=(showHeld||showSkipped)&&autoMerge.message?.trim()===deployWarningMessage;
    if(deployWarningMessage&&!alreadyShown){
      const line=worktreeNode('div',deployWarningMessage,'worktree-alert');
      line.setAttribute('role','alert');
      bar.append(line)
    }
    if(deliveryBlockerMessage&&deliveryBlockerMessage!==deployWarningMessage&&autoMerge?.message?.trim()!==deliveryBlockerMessage){
      const line=worktreeNode('div','自动合回/部署等待放行：'+deliveryBlockerMessage,'worktree-alert');
      line.setAttribute('role','alert');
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
  bar.hidden=!bar.childNodes.length;
  keepBottom()
}

async function runWorktreeAction(state,run){
  if(state.busy||!worktreeStateCurrent(state))return;
  state.busy=true;
  state.notice='';
  drawWorktreeDetail(state);
  try{
    await run()
  }catch(error){
    if(worktreeStateCurrent(state))rememberWorktreeIntegrationJob(state,error.data?.latest_integration_job);
    state.notice=[error.message,worktreeStashNotice(error.data)].filter(Boolean).join(' ');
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
  if(record&&target&&Object.hasOwn(data,'deploy_callback'))target.deploy_callback=record.deploy_callback??data.deploy_callback;
  rememberWorktreeIntegrationJob(state,data.latest_integration_job);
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
  if(typeof waiter.worktree_auto_deploy==='boolean')payload.worktree_auto_deploy=waiter.worktree_auto_deploy;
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

function worktreeStashNotice(receipt){
  if(receipt?.stash_preserved!==true)return '';
  const ref=typeof receipt.stash_ref==='string'?receipt.stash_ref:'';
  const shortRef=/^[a-f0-9]+$/i.test(ref)?ref.slice(0,8):ref;
  return '主干改动已安全保存在 git stash'+(shortRef?'（'+shortRef+'）':'')+'。'
}

function finishWorktreeMerge(state,data,deployRequested,alreadyMerged=false){
  const record=data.record||data.worktree||state.task.worktree;
  if(record&&data.deploy_handoff)data={...data,record:{...record,deploy_handoff:data.deploy_handoff}};
  const handoff=data.deploy_handoff||record?.deploy_handoff||record?.auto_merge?.deploy_handoff;
  const warnings=[data.cleanup?.ok===false?data.cleanup.error||'隔离目录清理失败':'',
    worktreeStashNotice(data),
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
  const integration=state.integrationJob||wt.auto_merge;
  target.value=(integration?.state==='blocked'&&integration.target_branch)||wt.meta?.default_target_branch||'';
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
  const deploy=worktreeCheck('合回后立即基于主分支部署',Boolean(wt.deferred_deploy?.requested||wt.auto_deploy_after_merge!==false));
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
