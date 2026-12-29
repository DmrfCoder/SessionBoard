// One row of the task list: status, icon and times.

function initialCustomTitleDraft(task){
  return typeof task?.custom_title==='string'&&task.custom_title.trim()
    ?task.custom_title.trim()
    :cleanTaskTitle(task)
}

const failedSessionTitleDrafts=new Map();

function persistSessionCustomTitle(id,nextTitle,{draft=nextTitle,onStart,onError}={}){
  const normalized=String(nextTitle??'').replace(/\s+/g,' ').trim().slice(0,120);
  const key=archiveOverrideKey(archiveScope(),id);
  return changeSessionFields(
    id,pendingTitleOverrides,
    task=>{
      const autoTitle=typeof task.auto_title==='string'?task.auto_title:(task.title||'');
      return {auto_title:autoTitle,custom_title:normalized||null,title:normalized||autoTitle}
    },
    (task,patch)=>(task.custom_title||null)===patch.custom_title,
    async(request,patch)=>{
      const headers={'Content-Type':'application/json'};
      let response=await request('/api/sessions/'+id+'/title',{
        method:'POST',headers,body:JSON.stringify({title:normalized})
      });
      if(response.status===403){
        response=await request('/api/sessions/'+id+'/read',{
          method:'POST',headers,body:JSON.stringify({custom_title:normalized,mark_read:false})
        })
      }
      let data={};
      try{
        data=(typeof readJson==='function'?await readJson(response):JSON.parse(await response.text()))||{}
      }catch(e){}
      if(!response.ok){
        throw Error(data.error||(typeof responseProblem==='function'?responseProblem(response.status):'HTTP '+response.status))
      }
      const customTitle=Object.prototype.hasOwnProperty.call(data,'custom_title')?data.custom_title||null:patch.custom_title;
      const autoTitle=typeof data.auto_title==='string'?data.auto_title:patch.auto_title;
      return {auto_title:autoTitle,custom_title:customTitle,title:typeof data.title==='string'?data.title:customTitle||autoTitle}
    },
    ()=>{
      failedSessionTitleDrafts.delete(key);
      onStart?.()
    },
    (failure,scope)=>{
      const error=uiText('detail.renameFailed','重命名失败：{error}',{error:failure.message||'请稍后重试'});
      failedSessionTitleDrafts.set(key,{value:draft,error});
      reportSessionMutationError(error,scope);
      if(scope===archiveScope())onError?.()
    }
  )
}

function cleanTaskTitle(task){
  const custom=typeof task?.custom_title==='string'?task.custom_title.trim():'';
  if(custom)return custom;
  let title=String(task?.auto_title||task?.title||uiText('sidebar.untitledTask','未命名任务')).trim();
  const proj=String(task?.project_name||'').trim();
  if(proj&&title.length>proj.length+1){
    const lt=title.toLowerCase(),lp=proj.toLowerCase();
    for(const sep of ['-',' - ','·',' · ',': ','：','/',' ']){
      if(lt.startsWith(lp+sep)){
        const rest=title.slice(proj.length+sep.length).trim();
        if(rest)return rest
      }
    }
  }
  return title||uiText('sidebar.untitledTask','未命名任务')
}

function isPlaceholderProjectName(name){
  return /^(?:group|dm)$/i.test(String(name||'').trim())
}

function cleanGroupName(rawName,fallbackId=''){
  const cleaned=String(rawName||'').replace(/\s+/g,' ').trim().replace(/[,，、\s]+$/g,'').trim();
  if(cleaned)return cleaned;
  const fid=String(fallbackId||'').trim();
  return fid||uiText('sidebar.ungrouped','未分组')
}

const GENERIC_TOPIC_TITLE_RE=/^(?:核心结论|结论|排查结论|核查结论|分析结论|研判结论|私下研判|摘要|总结|回复|汇报|进展|更新|咨询|问题|情况说明|未命名任务|新话题|话题)[：:。！!？?…\s]*$/u;

function normalizeTopicMatchKey(text){
  return String(text||'').replace(/[\s,，、·・•|:\-—：/…\.。!！?？()（）【】\[\]]+/g,'').toLowerCase()
}

function commonTopicPrefixLen(a,b){
  const len=Math.min(a.length,b.length);
  let i=0;
  while(i<len&&a[i]===b[i])i++;
  return i
}

function extractGroupMemberTokens(text){
  return String(text||'')
    .replace(/等\s*\d+\s*人.*$/u,'')
    .split(/[,，、]+/)
    .map(part=>part.replace(/\s+/g,' ').trim().toLowerCase())
    .filter(part=>part.length>=2)
}

function isBracketPrefixMatchingGroup(inner,groupCandidates){
  const normInner=normalizeTopicMatchKey(inner);
  if(normInner.length<2)return false;
  const innerTokens=extractGroupMemberTokens(inner);
  for(const g of groupCandidates){
    const normGroup=normalizeTopicMatchKey(g);
    if(!normGroup)continue;
    if(normInner===normGroup)return true;
    if(commonTopicPrefixLen(normInner,normGroup)>=4)return true;
    const groupTokens=extractGroupMemberTokens(g);
    if(groupTokens.length>=2&&innerTokens.length>=1){
      const groupSet=new Set(groupTokens);
      if(innerTokens.some(tok=>groupSet.has(tok)))return true
    }
  }
  return false
}

function fallbackTopicTitleFromSummary(summary){
  let s=String(summary||'').replace(/\s+/g,' ').trim();
  if(!s)return '';
  s=s.replace(/\*\*(.+?)\*\*/g,'$1').replace(/__(.+?)__/g,'$1').trim();
  const shellRe=/^(?:核心结论|排查结论|核查结论|分析结论|研判结论|结论|总结|摘要|私下研判|暂交私下研判|回复|说明)\s*(?:[（(][^）)]{0,48}[）)])?\s*[：:·・•|\-—]+\s*/u;
  for(let i=0;i<3;i++){
    const next=s.replace(shellRe,'').trim();
    if(next===s)break;
    s=next
  }
  s=s.replace(/^[（(]\s*(?:暂交)?私下研判[^）)]{0,32}[）)]\s*[：:·・•|\-—]?\s*/u,'').trim();
  s=s.replace(/^[,，、·・•|\-—:：\s]+/,'').trim();
  if(!s||GENERIC_TOPIC_TITLE_RE.test(s))return '';
  const firstClause=s.split(/[。！？\n；;]/u).map(x=>x.trim()).find(Boolean)||s;
  const chosen=firstClause.length>=8?firstClause:s;
  return chosen.replace(/[,，、;；:：\s]+$/,'').trim()
}

function cleanTopicTitle(task,groupNameOverride=''){
  const rawGroup=String(groupNameOverride||task?.group_name||'').replace(/\s+/g,' ').trim();
  const cleanedGroup=rawGroup?cleanGroupName(rawGroup,''):'';
  const custom=typeof task?.custom_title==='string'?task.custom_title.trim():'';
  const base=custom||String(task?.topic_title||task?.auto_title||task?.title||'').replace(/\s+/g,' ').trim();
  if(!base){
    const fromSummary=fallbackTopicTitleFromSummary(task?.summary_one_liner);
    return fromSummary||cleanTaskTitle(task)
  }
  let title=base;
  const candidates=[];
  if(cleanedGroup)candidates.push(cleanedGroup);
  if(rawGroup&&rawGroup!==cleanedGroup)candidates.push(rawGroup);
  for(let pass=0;pass<2;pass++){
    let changed=false;
    const bracketMatch=title.match(/^(?:【([^】]{1,80})】|\[([^\]]{1,80})\])\s*(?:[·・•|:\-—：/]+\s*)?/u);
    if(bracketMatch&&candidates.length){
      const inner=(bracketMatch[1]||bracketMatch[2]||'').trim();
      const rest=title.slice(bracketMatch[0].length).trim();
      if(rest&&isBracketPrefixMatchingGroup(inner,candidates)){
        title=rest;
        changed=true
      }
    }
    for(const g of candidates){
      const esc=g.replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
      const sepRe=new RegExp('^'+esc+'[,，、]*\\s*[·・•|:\\-—：/]\\s*','iu');
      if(sepRe.test(title)){
        const rest=title.replace(sepRe,'').trim();
        if(rest){
          title=rest;
          changed=true;
          break
        }
      }
    }
    if(!changed)break
  }
  const trimmed=title.replace(/^[,，、·・•|\-—:：\s]+/,'').trim();
  if(!custom){
    const normTrimmed=normalizeTopicMatchKey(trimmed);
    const normGroup=normalizeTopicMatchKey(cleanedGroup);
    const isPlaceholder=!trimmed||GENERIC_TOPIC_TITLE_RE.test(trimmed)||(normGroup&&normTrimmed===normGroup);
    if(isPlaceholder){
      const fromSummary=fallbackTopicTitleFromSummary(task?.summary_one_liner);
      if(fromSummary)return fromSummary
    }
  }
  return trimmed||base
}

function compactRowContextAlert(task){
  if(!task||task.status!=='completed'||taskRowError(task)||task.team?.enabled)return null;
  if(typeof taskContextHealth!=='function')return null;
  const health=taskContextHealth(task);
  return health&&(health.level==='warning'||health.level==='danger')?health:null;
}

function compactRowUsage(task){
  if(!task||task.status!=='completed')return '';
  if(taskRowError(task))return '出错结束';
  const bits=[];
  const m=task.provider==='claude'&&typeof claudeModelName==='function'?claudeModelName(task.model):task.provider==='antigravity'&&typeof antigravityModelName==='function'?antigravityModelName(task.model):'';
  if(m&&!m.includes('默认'))bits.push(m.replace(/^Gemini\s+/,''));
  const ctxAlert=compactRowContextAlert(task);
  if(ctxAlert){
    const short=typeof contextTokensShort==='function'?contextTokensShort(ctxAlert.tokens):Math.round(ctxAlert.tokens/1000)+'K';
    bits.push('上下文 '+short+(ctxAlert.coldCache?' · 已冷':''));
    return bits.join(' · ')
  }
  if(Number.isFinite(task.last_turn_tokens)&&typeof compactTokens==='function')bits.push(compactTokens(task.last_turn_tokens));
  else if(Number.isFinite(task.last_turn_tokens))bits.push(String(task.last_turn_tokens)+' tok');
  if(bits.length<2&&Number.isFinite(task.last_turn_duration_ms)&&typeof durationText==='function')bits.push(durationText(task.last_turn_duration_ms));
  return bits.join(' · ')
}

const STALE_RUNNING_SECONDS=180;

function staleWaitDuration(elapsedSec,compact=false){
  const mins=Math.max(1,Math.floor(Math.max(0,Number(elapsedSec)||0)/60));
  if(mins<60)return mins+(compact?'分':'分钟');
  const h=Math.floor(mins/60),m=mins%60;
  return h+'小时'+(m?m+'分':'')
}

function parseMessageTimeMs(ts){
  if(typeof ts==='string'){
    const value=ts.trim();
    if(!/^[+-]?\d+(\.\d+)?$/.test(value)){
      const ms=Date.parse(value);
      return Number.isFinite(ms)&&ms>0?ms:0
    }
    ts=Number(value)
  }
  if(typeof ts!=='number'||!Number.isFinite(ts)||ts<=0)return 0;
  const ms=ts<1e12?ts*1000:ts;
  return ms<=8.64e15?ms:0
}

function latestServerMessageMs(task){
  if(!task||typeof selected==='undefined'||!selected||task.session_id!==selected)return 0;
  if(typeof serverMessages==='undefined'||!Array.isArray(serverMessages)||!serverMessages.length)return 0;
  let latest=0;
  for(let i=serverMessages.length-1;i>=0;i--){
    const ms=parseMessageTimeMs(serverMessages[i]?.timestamp);
    if(ms>latest)latest=ms;
    if(latest>0&&serverMessages.length-i>=8)break
  }
  return latest
}

function activeSubagentsOf(task){
  if(!task||task.status!=='running'||!Array.isArray(task.active_subagents)||!task.active_subagents.length)return [];
  const out=[];
  for(const raw of task.active_subagents){
    if(!raw||typeof raw!=='object')continue;
    const name=String(raw.name||'').trim()||uiText('status.subagentFallback','子代理');
    const summary=String(raw.summary||'').trim();
    const updatedAt=Number(raw.updated_at||0)||0;
    const id=String(raw.id||name);
    const kind=String(raw.kind||'subagent');
    out.push({id,name,summary,updated_at:updatedAt,kind})
  }
  return out
}

function runningStaleSeconds(task,nowMs=Date.now(),extraLastMs=0){
  if(!task||task.status!=='running')return 0;
  if(task.needs_approval||Number(task.pending_approvals)>0||task.awaiting||task.pending_questions?.length||task.needs_input||task.status_pending)return 0;
  let subMaxSec=Number(task.subagent_activity_at||0)||0;
  for(const s of activeSubagentsOf(task)){
    if(s.updated_at>subMaxSec)subMaxSec=s.updated_at
  }
  const lastActSec=Math.max(
    Number(task.last_activity_at||0)||0,
    Number(task.updated_at||0)||0,
    Number(task.turn_started_at||0)||0,
    subMaxSec
  );
  if(!(lastActSec>0))return 0;
  const extra=Number(extraLastMs||0)||0;
  const lastMs=Math.max(lastActSec*1000,extra>0?extra:0);
  const now=Number(nowMs);
  if(!Number.isFinite(now))return 0;
  if(now>=1e12&&lastMs<1e12)return 0;
  const elapsedSec=Math.floor((now-lastMs)/1000);
  return elapsedSec>=STALE_RUNNING_SECONDS?elapsedSec:0
}

function integratorPendingLabel(task){
  const labels=[];
  if(task?.needs_approval||Number(task?.pending_approvals)>0)labels.push(uiText('status.needsApproval','待审批'));
  if(task?.awaiting==='question'||Boolean(task?.pending_questions?.length))labels.push(uiText('status.awaitingQuestion','待回答'));
  if(!labels.length&&task?.status==='running'&&task?.needs_input)labels.push(uiText('status.waitingInput','等待你处理'));
  return labels.join(' · ')
}

// Running: a spinner. Done: a check, green while unread, grey once read.
function taskStatusLabel(task,detail=false){
  if(task?.is_repo_integrator===true){
    const base=worktreeIntegratorSubtitle(worktreeIntegratorInfo(task));
    const pending=integratorPendingLabel(task);
    return pending?base+' · '+pending:base
  }
  if(task?.is_draft_creating||task?.status==='launching')return '创建中…';
  if(task?.team?.status==='paused_checkpoint'&&['deterministic_gate_pause','orchestration_review_required'].includes(task.team.checkpoint?.kind))return '交付门禁受阻';
  if(task?.needs_approval)return uiText('status.needsApproval','待审批');
  if(task?.awaiting==='question'||task?.pending_questions?.length)return uiText('status.awaitingQuestion','待回答');
  if(task?.team?.status==='paused_checkpoint'){
    if(task.team.checkpoint?.kind==='service_restart')return '重启恢复中';
    return '待确认阶段';
  }
  if(task?.team?.status==='running'&&task.team.final_gate_state?.status==='reject')return '终验打回返修';
  if(task?.team?.status==='running'&&task.team.phase_label)return task.team.phase_label;
  if(task?.status_pending)return uiText('status.pendingCheck','状态待核对');
  if(task?.status==='running'){
    if(task.needs_input)return uiText('status.waitingInput','等待你处理');
    if(task?.team?.enabled&&task.team.active_role_name)return '正在执行 · '+task.team.active_role_name;
    return uiText('status.running','正在执行')
  }
  if(teamGateNeedsRuling(task))return '终验待裁决';
  if(task?.team?.final_gate_state?.status==='error')return '终验暂不可用';
  if(task?.handoff_report_pending===true&&task.team?.status!=='running'){
    const callback=task.deploy_callback||task.worktree?.deploy_callback;
    return callback?.batch_seq?'第 '+callback.batch_seq+' 批部署中':'等待部署回调'
  }
  if(typeof Tatai!=='undefined'&&Tatai.i18n&&Tatai.i18n.locale!=='zh-CN'&&Tatai.i18n.has?.('status.completed'))return Tatai.i18n.t('status.completed');
  return '已完成'
}

function teamGateNeedsRuling(task){
  return task?.team?.enabled&&task.team.status!=='running'&&task.team.final_gate_state?.status==='fuse_warning';
}

function taskRowError(task){
  if(task.team?.final_gate_state?.status==='accepted'&&String(task.last_error||'').startsWith('终验门禁熔断，待人工裁决。'))return '';
  return task.last_error;
}

function hasUnreadDot(task){
  return Boolean(task?.unread&&!task.unread_viewed)
}

function statusIcon(task){
  const icon=document.createElement('i');
  const needsAction=!!(teamGateNeedsRuling(task)||task.needs_approval||Number(task.pending_approvals)>0||task.awaiting||Boolean(task.pending_questions?.length)||(task.status==='running'&&task.needs_input));
  const state=needsAction?'approval':task.status_pending?'pending':task.status==='running'||task.status==='launching'||task.is_draft_creating?'running':hasUnreadDot(task)?'done-unread':'done';
  icon.className='status-icon '+state;
  icon.setAttribute('aria-hidden','true');
  if(state.startsWith('done'))icon.innerHTML='<svg viewBox="0 0 16 16"><circle cx="8" cy="8" r="7" fill="currentColor"/><path d="M4.6 8.3l2.2 2.2 4.6-4.8" fill="none" stroke="#fff" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  return icon
}

function taskSearchSnippet(searchHit,searchQuery){
  const box=document.createElement('div');
  box.className='task-search-snippet';
  const tag=document.createElement('span');
  tag.className='task-search-hit-tag';
  tag.textContent=searchHit.match_count>1
    ?uiText('sidebar.searchMessageHits','消息 · {count} 处',{count:searchHit.match_count})
    :uiText('sidebar.searchMessageHit','消息');
  box.append(tag,document.createTextNode(' '));

  const snippet=searchHit.snippet;
  const terms=String(searchQuery||'').trim().split(/\s+/).filter(Boolean).sort((a,b)=>b.length-a.length);
  let offset=0;
  if(terms.length){
    const pattern=new RegExp(terms.map(term=>term.replace(/[.*+?^{}$()|[\]\\]/g,'\\$&')).join('|'),'giu');
    for(const match of snippet.matchAll(pattern)){
      box.append(document.createTextNode(snippet.slice(offset,match.index)));
      const mark=document.createElement('mark');
      mark.className='task-search-mark';
      mark.append(document.createTextNode(match[0]));
      box.append(mark);
      offset=match.index+match[0].length
    }
  }
  box.append(document.createTextNode(snippet.slice(offset)));
  return box
}

function taskDispatchBadge(task){
  if(!task?.dispatch_source||task.is_repo_integrator||(typeof isShareGuest==='function'&&isShareGuest()))return null;
  const ds=task.dispatch_source;
  const suppressApiBadge=Boolean(String(task?.group_id||'').trim())||(typeof listMode!=='undefined'&&listMode==='group');
  const role=ds.source_role_mention?'@'+ds.source_role_mention:'';
  const meta=[role,ds.source_team_name].filter(Boolean).join(' · ');
  switch(ds.kind){
    case 'team':return {label:role?'编队 '+role+' 派发':'编队派发',tone:'dispatch-team',
      title:'派发自：'+(ds.source_title||ds.source_session_id||'原会话')+(meta?'（'+meta+'）':'')};
    case 'session':return {label:'会话派发',tone:'dispatch-session',title:'派发自：'+(ds.source_title||ds.source_session_id||'原会话')};
    case 'schedule':return {label:'定时派发',tone:'dispatch-schedule',title:'由定时任务「'+(ds.schedule_name||ds.schedule_job_id||'定时任务')+'」派发'};
    default:return suppressApiBadge?null:{label:'接口派发',tone:'dispatch-api',title:'由本地接口派发'+(ds.caller?'（'+ds.caller+'）':'')}
  }
}

function taskWatchBadge(task){
  const watches=task.async_watches||[];
  const callbacks=watches.filter(watch=>watch.status==='callback_pending');
  if(callbacks.length){
    const blocked=callbacks.some(watch=>watch.pending_callback?.status==='dead_letter'||watch.pending_callback?.wait_reason==='checkpoint_blocked');
    return {label:blocked?'回调待处理':'回调排队中',tone:blocked?'error':'warning',title:callbacks.map(watch=>watch.pending_callback?.last_error||watch.pending_callback?.excerpt||'回调排队重试中').join(' · ')}
  }
  const active=watches.filter(watch=>watch.status==='active');
  if(!active.length){
    return watches.some(watch=>['paused','paused_error'].includes(watch.status))
      ? {label:'守望已暂停',tone:'paused'} : null
  }
  if(task.is_draft_creating||['running','launching'].includes(task.status)||task.team?.status==='running')return null;
  const checks=active.reduce((count,watch)=>count+(watch.check_count||0),0);
  const ids=new Set(active.flatMap(watch=>watch.external_ids||[]));
  return {label:'守望中',tone:'watching',title:'已查 '+checks+' 次 · '+ids.size+' 个外部任务'}
}

function taskDeployCallbackBadge(task){
  if(task.is_draft_creating||['running','launching'].includes(task.status)||task.team?.status==='running')return null;
  const callback=task.deploy_callback||task.worktree?.deploy_callback;
  if(callback?.state==='armed'&&['merging','queued','started','deferred_waiting'].includes(callback.batch_state)){
    return {label:'部署中 · 待回调',tone:'watching'}
  }
  if(callback?.state==='pending')return {label:'回调待投递',tone:'watching'};
  if(callback?.state==='failed')return {label:'回调失败',tone:'error'};
  return null
}

function taskRow(task,searchHit,searchQuery){
  const creating=!!task.is_draft_creating;
  const active=creating?typeof draft!=='undefined'&&draft?.id===task.draft_id:task.session_id===selected;
  const running=task.status==='running'||task.status==='launching'||creating;
  const staleSec=creating?0:runningStaleSeconds(task,Date.now(),latestServerMessageMs(task));
  const isStalled=staleSec>=STALE_RUNNING_SECONDS;
  const pendingApprovals=Number(task.pending_approvals||0);
  const needsAction=!!(teamGateNeedsRuling(task)||task.needs_approval||pendingApprovals>0||task.awaiting||Boolean(task.pending_questions?.length)||(task.status==='running'&&task.needs_input));
  const hasGroupMeta=Boolean(String(task?.group_id||'').trim());
  const inGroupMode=typeof listMode!=='undefined'&&listMode==='group';
  const suppressRowNoise=hasGroupMeta||inGroupMode;
  const a=document.createElement('a');
  a.className='task'+(active?' selected':'')+(hasUnreadDot(task)?' unread':'')+(task.board_archived?' archived':'')+(hasGroupMeta?' has-group-meta':'');
  a.href=creating
    ?(typeof boardListUrl==='function'?boardListUrl():boardPath('/'))
    :(typeof boardTaskUrl==='function'?boardTaskUrl(task.session_id):boardPath('/?task='+encodeURIComponent(task.session_id)));
  a.setAttribute('aria-current',active?'true':'false');
  const top=document.createElement('div');
  top.className='task-top';
  if(needsAction){
    const ind=document.createElement('span');
    ind.className='ask-dot';
    ind.setAttribute('aria-hidden','true');
    top.append(ind)
  }else if(running){
    const ind=document.createElement('span');
    ind.className='spin-dot'+(isStalled?' stalled':'');
    ind.setAttribute('aria-hidden','true');
    top.append(ind)
  }else if(hasUnreadDot(task)){
    const ind=document.createElement('span');
    ind.className='unread-dot';
    ind.setAttribute('aria-hidden','true');
    top.append(ind)
  }
  const title=document.createElement('div');
  title.className='task-title';
  if(task.is_repo_integrator===true){
    title.className+=' task-integrator-title';
    const badge=document.createElement('span');
    badge.className='task-integrator-badge';
    badge.textContent='集成与发布';
    const project=document.createElement('span');
    project.className='task-integrator-project';
    project.textContent=task.project_name||uiText('sidebar.localTask','本地任务');
    project.title=project.textContent;
    title.append(badge,project)
  }else{
    title.textContent=hasGroupMeta?cleanTopicTitle(task):cleanTaskTitle(task)
  }
  const time=document.createElement('span');
  time.className='task-time';
  time.textContent=dateTime.format(new Date((task.last_activity_at||task.updated_at)*1000));
  top.append(title,time);
  const bottom=document.createElement('div');
  bottom.className='task-bottom';
  if(task.is_repo_integrator===true){
    const subtitle=document.createElement('span');
    subtitle.className='task-integrator-subtitle'+(needsAction?' is-pending':'');
    subtitle.textContent=taskStatusLabel(task);
    subtitle.title=subtitle.textContent;
    bottom.append(subtitle);
  }else{
    const dot=statusIcon(task);
    const errorText=taskRowError(task);
    const compactMeta=suppressRowNoise?(errorText?'出错结束':''):compactRowUsage(task);
    const isActionState=!!(needsAction||task.status_pending||running);
    const status=document.createElement('span');
    status.className='state-tag'+(needsAction?' approval':running?(isStalled?' running stalled':' running'):compactMeta?' done-with-meta':'');
    if(pendingApprovals>0&&task.awaiting==='question'){
      status.textContent=uiText('status.awaitingQuestion','待回答')
    }else if(isStalled){
      status.textContent=uiText('status.stalledCompact','已等待 {duration}',{duration:staleWaitDuration(staleSec,true)});
      status.title=uiText('status.stalledTooltip','已超过 3 分钟未产生新步骤，可能正在等待耗时后台命令或系统权限弹窗')
    }else{
      status.textContent=taskStatusLabel(task)
    }
    if(pendingApprovals>0&&task.awaiting!=='question')status.hidden=true;
    const hostProj=document.createElement('span');
    hostProj.className='task-host-proj';
    hostProj.append(hostIcon(task.team?.enabled?'team':task.provider));
    const hideProjTag=suppressRowNoise&&(inGroupMode||isPlaceholderProjectName(task.project_name));
    if(!hideProjTag){
      const proj=document.createElement('span');
      proj.className='proj-tag';
      proj.textContent=task.project_name||uiText('sidebar.localTask','本地任务');
      hostProj.append(proj)
    }
    if(task.team?.enabled){
      const ttag=document.createElement('span');
      ttag.className='team-row-tag';
      ttag.textContent='协同 '+(task.team.roles?.length||0);
      ttag.title=task.team.name||'多 Agent 协同会话';
      hostProj.append(ttag)
    }
    const sep=document.createElement('span');
    sep.className='task-sep';
    sep.textContent='·';
    bottom.append(dot,status);
    if(pendingApprovals>0){
      const badge=document.createElement('span');
      badge.className='approval-badge';
      badge.textContent=uiText('status.pendingApprovalsBadge','待审批（{count}）',{count:pendingApprovals});
      bottom.append(badge)
    }
    bottom.append(hostProj,sep);
    if(!isActionState&&compactMeta){
      const meta=document.createElement('span');
      const error=errorText;
      const ctxAlert=error?null:compactRowContextAlert(task);
      meta.className='task-meta-info'+(error?' has-error':ctxAlert?(ctxAlert.level==='danger'?' is-context-danger':' is-context-warning'):'');
      meta.textContent=compactMeta;
      if(error)meta.title=String(error);
      else if(ctxAlert){
        const short=typeof contextTokensShort==='function'?contextTokensShort(ctxAlert.tokens):Math.round(ctxAlert.tokens/1000)+'K';
        meta.title='当前上下文 '+short+(ctxAlert.coldCache?'（缓存已过期，续聊将触发全量冷写）':'（上下文较高）')+'，建议进入后点击「新会话接力」';
      }
      bottom.append(meta)
    }
  }
  a.append(top,bottom);
  const badges=[taskDispatchBadge(task),taskWatchBadge(task),taskDeployCallbackBadge(task)].filter(Boolean);
  if(badges.length){
    const meta=document.createElement('div');
    meta.className='task-watch-meta';
    for(const {label,tone,title} of badges){
      const badge=document.createElement('span');
      badge.className='async-watch-tag'+(tone.startsWith('dispatch-')?' task-dispatch-tag':'');
      badge.dataset.tone=tone;
      badge.textContent=label;
      if(title)badge.title=title;
      meta.append(badge)
    }
    a.append(meta)
  }
  if(creating){
    a.addEventListener('click',event=>{
      event.preventDefault();
      if(typeof navigateToPendingDraft==='function')navigateToPendingDraft(task.draft_id)
    });
    return a
  }
  if(typeof searchHit?.snippet==='string'&&searchHit.snippet)a.append(taskSearchSnippet(searchHit,searchQuery));
  if(typeof prefetchSessionIntent==='function'){
    a.addEventListener('pointerdown',event=>{
      if(event.button===0&&event.isPrimary!==false&&!(event.metaKey||event.ctrlKey||event.shiftKey||event.altKey))prefetchSessionIntent(task.session_id)
    });
    a.addEventListener('mouseenter',event=>{
      if(event.pointerType!=='touch'&&!event.sourceCapabilities?.firesTouchEvents&&matchMedia('(any-hover:hover)').matches)prefetchSessionIntent(task.session_id)
    });
  }
  a.addEventListener('click',event=>{
    if(event.metaKey||event.ctrlKey||event.shiftKey||event.altKey)return;
    if(Number(a.dataset.swipeSuppressUntil||0)>Date.now()){event.preventDefault();return}
    const wrap=a.parentNode;
    if(wrap?.classList?.contains?.('swiped')){
      event.preventDefault();
      if(typeof closeSwipeRow==='function')closeSwipeRow(wrap);
      return
    }
    event.preventDefault();
    navigateToTask(task.session_id,true)
  });
  return a
}

function activityTime(task){
  return Number(task.last_activity_at||task.updated_at||task.created_at||0)
}

// When the latest message was sent: fixed while that turn runs, so the list does not reshuffle.
function promptTime(task){
  return Number(task.prompt_at||(task.status==='running'||task.status==='launching'?(task.turn_started_at||task.created_at):0)||activityTime(task))
}
