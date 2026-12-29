// Rendering the conversation, from the cache or the board, and marking sessions read.

let pendingCacheLoad=null;
let autoOlderBackfillState={id:null,generation:null,count:0};
function scheduleAutoOlderBackfill(preserveViewport=false,prependOlder=false){
  const generation=typeof selectionGeneration==='undefined'?null:selectionGeneration;
  if(autoOlderBackfillState.id!==selected||autoOlderBackfillState.generation!==generation){
    autoOlderBackfillState={id:selected,generation,count:0};
  }
  const state=autoOlderBackfillState;
  const canBackfill=()=>selected&&selected===state.id&&generation===(typeof selectionGeneration==='undefined'?null:selectionGeneration)
    &&typeof hasOlderMessages!=='undefined'&&hasOlderMessages
    &&!(typeof loadingOlderMessages!=='undefined'&&loadingOlderMessages)
    &&!(typeof olderMessagesError!=='undefined'&&olderMessagesError)
    &&!(typeof syncFailed!=='undefined'&&syncFailed)&&serverMessages.length>0&&state.count<3;
  if((preserveViewport&&!prependOlder)||!canBackfill()||typeof requestAnimationFrame!=='function')return;
  requestAnimationFrame(()=>{
    if(autoOlderBackfillState!==state||!canBackfill()||(lastConversationRender?.preserveViewport&&!prependOlder))return;
    const view=$('conversation');
    if(view?.clientHeight>0&&view.scrollHeight<=view.clientHeight+48){
      state.count++;
      requestOlderConversationMessages();
    }
  });
}
const CACHE_LOADING_GRACE_MS=100;
let conversationLoadingTimer=null;

function cancelConversationLoading(){
  if(conversationLoadingTimer!==null)clearTimeout(conversationLoadingTimer);
  conversationLoadingTimer=null
}

function loadingConversationNode(text){
  if(typeof document==='undefined'||typeof document.createElement!=='function')return empty(text||'正在加载对话内容…');
  const wrap=document.createElement('div');
  wrap.className='conv-loading-shell';
  wrap.setAttribute('role','status');
  wrap.setAttribute('aria-live','polite');
  const head=document.createElement('div');
  head.className='conv-loading-head';
  const spin=document.createElement('span');
  spin.className='board-loading-spinner';
  spin.setAttribute('aria-hidden','true');
  const label=document.createElement('span');
  label.className='conv-loading-text';
  label.textContent=text||'正在加载对话内容…';
  head.append(spin,label);
  const skel=document.createElement('div');
  skel.className='conv-loading-skeleton';
  for(const cls of ['is-user','is-ai','is-ai-short']){
    const card=document.createElement('div');
    card.className='conv-skeleton-bubble '+cls;
    const l1=document.createElement('div');
    l1.className='computer-skeleton-line is-title';
    const l2=document.createElement('div');
    l2.className='computer-skeleton-line is-meta';
    card.append(l1,l2);
    skel.append(card)
  }
  wrap.append(head,skel);
  return wrap
}

function applyCachedConversation(id,entry){
  if(!entry||selected!==id||shownRevision>=0||serverMessages.length>0)return false;
  cancelConversationLoading();
  if(typeof messageCache!=='undefined')messageCache?.touch?.(id,{opened:true});
  serverMessages=entry.messages;
  const windowStart=Number.isInteger(entry.windowStart)&&entry.windowStart>0?entry.windowStart:0;
  if(typeof serverWindowStart!=='undefined')serverWindowStart=windowStart;
  if(typeof serverTotalMessages!=='undefined')serverTotalMessages=Number.isInteger(entry.total)?entry.total:windowStart+entry.messages.length;
  if(typeof hasOlderMessages!=='undefined')hasOlderMessages=windowStart>0;
  shownRevision=entry.revision;
  shownStamp=entry.stamp||null;
  if(typeof pruneOptimisticForSelected==='function')pruneOptimisticForSelected(id);
  renderConversation();
  return true
}

function showCachedConversation(id,generation=selectionGeneration){
  if(generation!==selectionGeneration||selected!==id)return Promise.resolve(false);
  cancelConversationLoading();
  const peeked=typeof messageCache!=='undefined'&&typeof messageCache?.peek==='function'?messageCache.peek(id):null;
  if(applyCachedConversation(id,peeked)){
    pendingCacheLoad=null;
    return Promise.resolve(true)
  }
  if(typeof optimisticItems==='function'&&optimisticItems(id).length)renderConversation();
  else{
    messages.replaceChildren();
    conversationLoadingTimer=setTimeout(()=>{
      conversationLoadingTimer=null;
      if(generation!==selectionGeneration||selected!==id||shownRevision>=0||serverMessages.length
        ||(typeof optimisticItems==='function'&&optimisticItems(id).length))return;
      messages.replaceChildren(loadingConversationNode('正在加载对话内容…'))
    },CACHE_LOADING_GRACE_MS);
  }
  const loader=(async()=>{
    try{
      if(typeof Tatai!=='undefined'&&Tatai.net?.isRelay&&typeof activeComputerScope==='function'&&!activeComputerScope()&&typeof Tatai.computers?.whenReady==='function'){
        await Promise.race([
          Tatai.computers.whenReady(),
          new Promise(resolve=>setTimeout(resolve,600)),
        ]);
        if(generation!==selectionGeneration||selected!==id)return false;
        const postReadyPeek=typeof messageCache!=='undefined'&&typeof messageCache?.peek==='function'?messageCache.peek(id):null;
        if(applyCachedConversation(id,postReadyPeek))return true;
      }
      const cacheScope=typeof activeComputerScope==='function'?activeComputerScope():'';
      const entry=await Promise.race([
        typeof messageCache!=='undefined'&&typeof messageCache?.load==='function'?messageCache.load(id):Promise.resolve(null),
        new Promise(resolve=>setTimeout(()=>resolve(null),1200)),
      ]);
      if(generation===selectionGeneration&&(typeof activeComputerScope!=='function'||activeComputerScope()===cacheScope)){
        return applyCachedConversation(id,entry)
      }
      return false
    }finally{
      if(pendingCacheLoad&&pendingCacheLoad.promise===loader)pendingCacheLoad=null
    }
  })();
  pendingCacheLoad={id,generation,promise:loader};
  return loader
}

function conversationIsRunning(task,status){
  if(task?.worktree_deploy_running===true)return true;
  if(task?.team?.enabled){
    if(['failed','canceled'].includes(status))return false;
    return task.team.status==='running'
  }
  return task?.status==='running'||['starting','running'].includes(status)
}

const teamConversationCards=new Set(['handoff','checkpoint','plan','gate','mode_divider','async_review_alert','stage_duration_notice']);
const teamOrchestrationBoundaries=new Set(['checkpoint','design_confirm','mode_divider','user_confirmation','error','worktree_deploy_event','worktree_integration_event','async_review_alert','stage_duration_notice','stage_budget_bypassed','l4_archive_blocked','probe_wait_start','probe_wait_done','system_trigger']);
const teamProcessKinds=new Set(['process','thinking','tool']);
const autonomousContinuationTriggerKinds=new Set(['async_watch','post_deploy_continue','schedule','gate_rework','async_review_fix']);
const autonomousBoundaryKinds=new Set(['checkpoint','design_confirm','user_confirmation','mode_divider','async_review_alert','error',
  'l4_archive_blocked','probe_wait_start','probe_wait_done','stage_duration_notice','stage_budget_bypassed']);

function isHistoricalServiceRestartCheckpoint(item,currentTask){
  const tm=item.team_meta;
  if((tm?.kind||item.kind)!=='checkpoint'||(tm?.checkpoint_kind||item.checkpoint_kind)!=='service_restart')return false;
  const active=currentTask?.team?.checkpoint;
  const id=tm?.checkpoint_id||item.checkpoint_id;
  return currentTask?.team?.status!=='paused_checkpoint'||active?.kind!=='service_restart'||
    !!(id&&active.checkpoint_id&&id!==active.checkpoint_id);
}

function isTeamOrchestrationItem(item,questionPrompt=typeof isQuestionPromptBubble==='function'&&isQuestionPromptBubble(item),currentTask){
  if(questionPrompt||item.worktree_deploy_child===true||item.worktree_conflict_child===true)return false;
  const meta=item.team_meta;
  const kind=meta?.kind||item.kind;
  if(isHistoricalServiceRestartCheckpoint(item,currentTask))return true;
  if(item.role==='user'||meta?.event==='l4_archive_blocked'||teamOrchestrationBoundaries.has(kind)||
    teamOrchestrationBoundaries.has(item.kind))return false;
  if(typeof isTeamOrchestrationDiagnostic==='function'&&isTeamOrchestrationDiagnostic(item))return true;
  if(kind==='gate')return ['PASS','REJECT'].includes(meta?.gate_verdict??item.gate_verdict);
  if(kind==='role_live')return item.phase!=='final_answer'||meta?.is_intermediate===true;
  return kind==='handoff'||kind==='plan'||kind==='probe_wait_rejected'||((!kind||kind==='role_reply')&&meta?.is_intermediate===true)
}

// Retain existing nodes and loaded images; only insert/remove changed children.
function syncConversationChildren(parent,nodes){
  let cursor=parent.firstChild;
  for(const node of nodes){
    if(node===cursor)cursor=cursor.nextSibling;else parent.insertBefore(node,cursor)
  }
  while(cursor){const next=cursor.nextSibling;cursor.remove();cursor=next}
}

function renderTeamOrchestrationGroup(groups,nodes,inProgress,keep){
  const foldKey='team-orch:'+selected+':'+groups[0].start;
  keep.add(foldKey);
  let cached=messageNodes.get(foldKey);
  if(!cached){
    const node=document.createElement('details');
    node.className='team-orchestration-group';
    node.dataset.foldKey=foldKey;
    node.dataset.scrollKey=foldKey;
    const summary=document.createElement('summary');
    summary.className='team-orchestration-summary';
    const title=document.createElement('span');
    title.className='team-orchestration-title';
    const count=document.createElement('span');
    count.className='team-orchestration-count';
    const metrics=document.createElement('span');
    metrics.className='team-orchestration-metrics';
    const action=document.createElement('span');
    action.className='team-orchestration-action';
    action.setAttribute('aria-hidden','true');
    const expand=document.createElement('span');
    expand.textContent=uiText('common.expand','展开');
    const collapse=document.createElement('span');
    collapse.textContent=uiText('common.collapse','收起');
    action.append(expand,collapse);
    summary.append(title,count,metrics,action);
    const body=document.createElement('div');
    body.className='team-orchestration-body';
    node.append(summary,body);
    const rememberOpen=()=>{
      if(node.open===cached.lastRenderedOpen)return;
      cached.lastRenderedOpen=node.open;
      if(cached.inProgress)cached.liveManualOpen=node.open;
      else writeFoldExpanded(foldKey,node.open);
    };
    cached={node,title,count,metrics,body,rememberOpen,lastRenderedOpen:node.open,liveManualOpen:null};
    node.addEventListener('toggle',rememberOpen);
    messageNodes.set(foldKey,cached);
  }
  // A click or jump can change open before the browser delivers its toggle event.
  cached.rememberOpen();
  const wasInProgress=cached.inProgress;
  cached.inProgress=inProgress;
  if(wasInProgress&&!inProgress){
    cached.liveManualOpen=null;
    writeFoldExpanded(foldKey,false);
  }
  const targetOpen=inProgress?(cached.liveManualOpen??true):readFoldExpanded(foldKey)===true;
  cached.lastRenderedOpen=targetOpen;
  if(cached.node.open!==targetOpen)cached.node.open=targetOpen;
  let count=0,durationMs=0,tokens=0;
  for(const [index,group] of groups.entries()){
    if(group.hiddenRestartCheckpoint)continue;
    count+=group.items.length;
    for(const item of group.items){
      const meta=item.team_meta;
      const metrics=item.turn_metrics||meta?.turn_metrics;
      const duration=Number(metrics?.duration_ms??meta?.duration_ms);
      const tokenCount=Number(metrics?.tokens??metrics?.total_tokens??meta?.tokens);
      if(Number.isFinite(duration)&&duration>0)durationMs+=duration;
      if(Number.isFinite(tokenCount)&&tokenCount>0)tokens+=tokenCount;
    }
    if(group.process&&group.items.length>1){
      const entries=nodes[index].querySelector('.process-list')?.children;
      for(let i=1;i<(entries?.length||0);i++)entries[i].dataset.scrollKey='server-'+(group.start+i);
    }
  }
  const title=inProgress?'编排进行中':'编排过程';
  const countText=count+' 项';
  const metricsText=[
    durationMs&&typeof durationText==='function'?durationText(durationMs):'',
    tokens&&typeof compactTokens==='function'?compactTokens(tokens):'',
  ].filter(Boolean).join(' · ');
  // Avoid replacing summary text nodes carrying an active chat-search highlight.
  if(wasInProgress!==inProgress){
    cached.node.dataset.running=inProgress?'1':'0';
    cached.title.textContent=title;
  }
  if(cached.count.textContent!==countText)cached.count.textContent=countText;
  if(cached.metrics.textContent!==metricsText)cached.metrics.textContent=metricsText;
  syncConversationChildren(cached.body,nodes);
  return cached.node
}

function isConversationFinalReply(item){
  const kind=item.team_meta?.kind||item.kind;
  return item.role==='assistant'&&item.phase==='final_answer'&&item.team_meta?.is_intermediate!==true&&
    !item.tool_only&&item.team_meta?.event!=='l4_archive_blocked'&&
    !(typeof isTeamOrchestrationDiagnostic==='function'&&isTeamOrchestrationDiagnostic(item))&&
    !String(kind||'').startsWith('probe_wait_')&&!String(item.kind||'').startsWith('probe_wait_')&&
    !teamConversationCards.has(kind)&&!teamOrchestrationBoundaries.has(kind)&&!teamOrchestrationBoundaries.has(item.kind);
}

function hasTeamFinalReplyAfter(groups,end){
  for(let i=end;i<groups.length;i++){
    const group=groups[i];
    if(group.conflictProcess)continue;
    const first=group.items?.[0];
    if(first?.team_meta?.kind==='user_confirmation')continue;
    if(group.optimistic||first?.role==='user'||first?.kind==='system_trigger')break;
    if(!group.questionPrompt&&group.items.some(isConversationFinalReply))return true;
  }
  return false
}

function isPlainPassGateItem(item){
  const meta=item?.team_meta;
  return (meta?.kind||item?.kind)==='gate'&&(meta?.gate_verdict??item?.gate_verdict)==='PASS'&&
    !(Array.isArray(meta?.advisory_notes??item?.advisory_notes)&&(meta?.advisory_notes??item?.advisory_notes).length)&&
    !(meta?.disclosed_blocker_pass||item?.disclosed_blocker_pass);
}

function groupConversationFolds(groups,nodes,liveGroup,keep,currentTask){
  const result=[];
  const batchSegments=new Map();
  const conflictSegments=new Map();
  const latestConflictStep=groups.findLast(group=>group.conflictProcess&&!group.conflictInteraction);
  let start=0;
  while(start<groups.length){
    const conflictGroup=groups[start].conflictProcess;
    if(conflictGroup){
      const steps=[],body=[],confirmations=[];
      let end=start;
      while(groups[end]?.conflictProcess===conflictGroup){
        const step=groups[end];
        if(step.conflictInteraction)confirmations.push({node:nodes[end],groups:[step]});
        else{steps.push(step);body.push(nodes[end])}
        end++
      }
      if(steps.length){
        const segment=conflictSegments.get(conflictGroup)||0;
        conflictSegments.set(conflictGroup,segment+1);
        result.push({node:renderWorktreeConflictProcess(steps,body,keep,currentTask,steps.at(-1)===latestConflictStep,segment),groups:steps});
      }
      result.push(...confirmations);
      start=end;
      continue
    }
    let end=start,team=false;
    // An ordinary process run joins only when it touches a team step in the same run.
    while(groups[end]?.processLike||groups[end]?.orchestration){
      team=team||groups[end].orchestration;
      end++;
    }
    if(end===start)end++;
    if(groups[start].deployProcess){
      const deployGroup=groups[start].deployProcess;
      while(groups[end]?.deployProcess===deployGroup)end++;
      let segment=groups[start].start;
      if(groups[start].batchSeq){
        segment=batchSegments.get(deployGroup)||0;
        batchSegments.set(deployGroup,segment+1)
      }
      result.push({node:renderWorktreeDeployProcess(groups[start],nodes.slice(start,end),keep,segment),groups:groups.slice(start,end)});
    }else if(team){
      const steps=groups.slice(start,end);
      const live=steps.at(-1)===liveGroup;
      if(steps.some(step=>!step.hiddenRestartCheckpoint&&!step.items?.every(isPlainPassGateItem))){
        result.push({node:renderTeamOrchestrationGroup(steps,nodes.slice(start,end),live&&!hasTeamFinalReplyAfter(groups,end),keep),groups:steps});
      }else for(let i=start;i<end;i++){
        nodes[i].hidden=true;
        result.push({node:nodes[i],groups:[groups[i]]});
      }
    }else for(let i=start;i<end;i++)result.push({node:nodes[i],groups:[groups[i]]});
    start=end;
  }
  return result
}

function isAutonomousBoundary(entry,currentTask){
  return entry.groups.some(group=>group.optimistic||group.questionPrompt||group.conflictInteraction||group.items.some(item=>{
    const kind=item.team_meta?.kind||item.kind;
    if(isHistoricalServiceRestartCheckpoint(item,currentTask))return false;
    if(item.kind==='system_trigger')return !autonomousContinuationTriggerKinds.has(item.trigger?.kind);
    if(kind==='gate')return !['PASS','REJECT'].includes(item.team_meta?.gate_verdict??item.gate_verdict);
    return item.team_meta?.event==='l4_archive_blocked'||(item.role==='user'&&!item.worktree_deploy_child&&!item.worktree_conflict_child)||
      autonomousBoundaryKinds.has(kind)||autonomousBoundaryKinds.has(item.kind);
  }))
}

function renderAutonomousCycles(rounds,keep){
  const firstStart=rounds[0][0].groups[0].start;
  const foldKey='auto-cycle:'+selected+':'+firstStart;
  keep.add(foldKey);
  let cached=messageNodes.get(foldKey);
  if(!cached){
    const node=document.createElement('details');
    node.className='autonomous-cycle-group';
    node.dataset.foldKey=foldKey;
    node.dataset.scrollKey=foldKey;
    node.open=readFoldExpanded(foldKey)===true;
    node.addEventListener('toggle',()=>writeFoldExpanded(foldKey,node.open));
    const summary=document.createElement('summary');
    summary.className='autonomous-cycle-summary';
    const title=document.createElement('strong');
    title.textContent=uiText('conversation.autonomousCycleTitle','自主推进过程');
    const count=document.createElement('span');
    count.className='autonomous-cycle-count';
    const metrics=document.createElement('span');
    metrics.className='autonomous-cycle-metrics';
    const action=document.createElement('span');
    action.className='autonomous-cycle-action';
    action.setAttribute('aria-hidden','true');
    for(const [key,fallback] of [['common.expand','展开'],['common.collapse','收起']]){
      const label=document.createElement('span');
      label.textContent=uiText(key,fallback);
      action.append(label)
    }
    summary.append(title,count,metrics,action);
    const body=document.createElement('div');
    body.className='autonomous-cycle-body';
    node.append(summary,body);
    cached={node,body,count,metrics};
    messageNodes.set(foldKey,cached)
  }
  const entries=rounds.flat();
  const counts={deploy:0,watch:0,schedule:0,rework:0};
  const triggerCategories={post_deploy_continue:'deploy',async_watch:'watch',schedule:'schedule',gate_rework:'rework',async_review_fix:'rework'};
  let durationMs=0,tokens=0;
  for(const entry of entries)for(const group of entry.groups)for(const item of group.items){
    const category=item.kind==='system_trigger'&&triggerCategories[item.trigger?.kind];
    if(Object.hasOwn(counts,category))counts[category]++;
    const usage=item.turn_metrics||item.team_meta?.turn_metrics;
    const duration=Number(usage?.duration_ms),tokenCount=Number(usage?.tokens??usage?.total_tokens);
    if(Number.isFinite(duration)&&duration>0)durationMs+=duration;
    if(Number.isFinite(tokenCount)&&tokenCount>0)tokens+=tokenCount;
  }
  const countsText=[
    counts.deploy&&uiText('conversation.autonomousCycleDeploy','{count} 次部署',{count:counts.deploy}),
    counts.watch&&uiText('conversation.autonomousCycleWatch','{count} 次守望',{count:counts.watch}),
    counts.schedule&&uiText('conversation.autonomousCycleSchedule','{count} 次定时',{count:counts.schedule}),
    counts.rework&&uiText('conversation.autonomousCycleRework','{count} 次返修',{count:counts.rework}),
    durationMs&&typeof durationText==='function'&&durationText(durationMs),
    tokens&&typeof compactTokens==='function'&&compactTokens(tokens),
  ].filter(Boolean).join(' · ');
  const countText=uiText('conversation.autonomousCycleCount','{count} 轮中间进展',{count:rounds.length});
  if(cached.count.textContent!==countText)cached.count.textContent=countText;
  if(cached.metrics.textContent!==countsText)cached.metrics.textContent=countsText;
  syncConversationChildren(cached.body,entries.map(entry=>entry.node));
  return cached.node
}

function foldAutonomousCycles(entries,keep,currentTask){
  const folded=[];
  let rounds=[],current=[];
  const flush=()=>{
    if(!rounds.length){
      for(const entry of current)folded.push(entry.node);
    }else{
      const meaningful=rounds.length>1||rounds[0].some(entry=>entry.groups.some(group=>
        !group.orchestration&&group.items.some(item=>isConversationFinalReply(item)||
          ['worktree_deploy_event','worktree_integration_event'].includes(item.kind))));
      if(meaningful)folded.push(renderAutonomousCycles(rounds,keep));
      else for(const entry of rounds[0])folded.push(entry.node);
      for(const entry of current)folded.push(entry.node)
    }
    rounds=[];current=[]
  };
  for(const entry of entries){
    if(isAutonomousBoundary(entry,currentTask)){
      flush();
      folded.push(entry.node);
      continue
    }
    const first=entry.groups[0].items[0];
    if(first.kind==='system_trigger'&&autonomousContinuationTriggerKinds.has(first.trigger?.kind)&&current.length){
      rounds.push(current);
      current=[]
    }
    current.push(entry)
  }
  flush();
  return folded
}

let pendingWorktreeBatch=null;

function openWorktreeBatch(sessionId,batchId,batchSeq){
  pendingWorktreeBatch=batchId||batchSeq?{sessionId,batchId,batchSeq,epoch:worktreeEpoch()}:null;
  navigateToTask(sessionId);
  if(typeof revealIntegratorDock==='function')revealIntegratorDock(sessionId)
}

function scrollToPendingWorktreeBatch(){
  const target=pendingWorktreeBatch;
  if(!target)return;
  if(selected!==target.sessionId||target.epoch!==worktreeEpoch()){
    pendingWorktreeBatch=null;
    return
  }
  const candidates=messages.querySelectorAll?.('[data-batch-id], [data-batch-seq]');
  const matches=node=>target.batchId
    ?node.dataset.batchId===target.batchId:node.dataset.batchSeq===String(target.batchSeq);
  const card=[...(candidates||[])].findLast(matches)||[...messages.children].findLast(matches);
  if(!card)return;
  pendingWorktreeBatch=null;
  const scroll=()=>{
    if(selected===target.sessionId&&target.epoch===worktreeEpoch()&&
      (card.parentNode===messages||messages.contains?.(card))){
      for(let node=card.parentNode;node&&node!==messages;node=node.parentNode){
        if(node.tagName!=='DETAILS')continue;
        if(node.classList.contains('autonomous-cycle-group')&&messages.classList.contains('final-only-mode')&&
          typeof setFinalOnly==='function')setFinalOnly(false);
        node.open=true;
        if(node.dataset.foldKey)writeFoldExpanded(node.dataset.foldKey,true);
      }
      card.tabIndex=-1;
      card.focus?.({preventScroll:true});
      if(typeof conversationScroller!=='undefined')conversationScroller?.detach?.();
      card.scrollIntoView({block:'nearest'})
    }
  };
  if(typeof requestAnimationFrame==='function')requestAnimationFrame(scroll);
  else scroll()
}

function renderWorktreeDeployProcess(group,nodes,keep,segment){
  const foldKey=selected+':'+group.deployProcess+':'+segment;
  keep.add(foldKey);
  let cached=messageNodes.get(foldKey);
  if(!cached){
    const node=document.createElement('details');
    node.className='worktree-deploy-process process-details';
    node.dataset.foldKey=foldKey;
    node.dataset.scrollKey=foldKey;
    node.open=readFoldExpanded(foldKey)===true;
    node.addEventListener('toggle',()=>writeFoldExpanded(foldKey,node.open));
    const summary=document.createElement('summary');
    summary.className='process-summary';
    summary.textContent=group.batchKind==='troubleshoot'?'排查过程':
      group.batchSeq?worktreeBatchName(group.batchSeq)+'部署过程':'主干部署过程';
    const body=document.createElement('div');
    body.className='worktree-deploy-process-body process-list';
    node.append(summary,body);
    cached={node,body};
    messageNodes.set(foldKey,cached)
  }
  syncConversationChildren(cached.body,nodes);
  return cached.node
}

function worktreeConflictStatus(task){
  const auto=task?.worktree?.auto_merge;
  const job=task?.worktree?.latest_integration_job;
  const sameJob=!auto?.job_id||!job?.job_id||auto.job_id===job.job_id;
  return {
    running:task?.worktree_conflict_running===true,
    state:auto?.state||job?.state,
    blocker:auto?.blocker||(sameJob?job?.blocker:null),
    requestId:auto?.request_id||(sameJob?job?.meta?.request_id:null),
    attempt:auto?.attempt||(sameJob?job?.conflict_attempts:null)
  }
}

function renderWorktreeConflictProcess(groupSteps,nodes,keep,currentTask,isLatestConflictGroup,segment){
  const group=groupSteps[0].conflictProcess;
  const foldKey=selected+':'+group+':'+segment;
  const items=groupSteps.map(step=>step.items[0]);
  const trigger=items.find(item=>item.worktree_conflict_trigger===true)||items[0];
  const last=items.findLast(item=>item.worktree_conflict_state);
  let state=last?.worktree_conflict_state||'completed';
  const attempt=trigger.worktree_conflict_attempt;
  if(isLatestConflictGroup){
    const live=worktreeConflictStatus(currentTask);
    const identified=group!=='conflict:default'&&!group.startsWith('conflict:idx:');
    const matching=live.requestId&&identified?group==='conflict:'+live.requestId
      :(!attempt||!live.attempt||Number(attempt)===Number(live.attempt));
    if(matching){
      if(live.running||['conflict_returning','resolving_conflict'].includes(live.state))state='running';
      else if(live.state==='blocked'&&(live.attempt||live.requestId||!live.blocker||['merge_conflict','conflict_limit_reached'].includes(live.blocker)))state='blocked';
      else if(live.state==='merged'||(live.attempt&&['queued','pending','merging'].includes(live.state)))state='completed';
    }
  }
  keep.add(foldKey);
  let cached=messageNodes.get(foldKey);
  if(!cached){
    const node=worktreeNode('details','','worktree-conflict-process process-details');
    node.dataset.foldKey=foldKey;
    node.dataset.scrollKey=foldKey;
    node.open=readFoldExpanded(foldKey)===true;
    node.addEventListener('toggle',()=>writeFoldExpanded(foldKey,node.open));
    const summary=worktreeNode('summary','','process-summary worktree-conflict-summary');
    const dot=worktreeNode('span','','worktree-conflict-dot');
    const title=worktreeNode('span','','worktree-conflict-title');
    const meta=worktreeNode('span','','worktree-conflict-meta');
    const arrow=worktreeNode('span','','worktree-conflict-arrow');
    dot.setAttribute('aria-hidden','true');
    arrow.setAttribute('aria-hidden','true');
    summary.append(dot,title,meta,arrow);
    const body=worktreeNode('div','','worktree-conflict-process-body process-list');
    node.append(summary,body);
    cached={node,title,meta,body};
    messageNodes.set(foldKey,cached)
  }
  cached.node.dataset.state=state;
  const title=(trigger.worktree_conflict_manual?'合回解冲突':'自动合回解冲突')+
    ({running:'中',completed:'已完成',blocked:'未完成'}[state]||'');
  const files=worktreeList(trigger.worktree_conflict_files);
  const meta=[attempt?'第 '+attempt+' 次':'',files.length?files.length+' 个冲突文件':trigger.worktree_conflict_branch].filter(Boolean).join(' · ');
  if(cached.title.textContent!==title)cached.title.textContent=title;
  if(cached.meta.textContent!==meta)cached.meta.textContent=meta;
  syncConversationChildren(cached.body,nodes);
  return cached.node
}

let lastConversationRender=null;
const conversationUploadFields=new Set(['file','preUpload','_uploadedBlob','_uploadedType','_uploadTransport']);
const conversationTailMetadata=new Set(['turn_metrics','current_turn_metrics','timestamp']);

function conversationMessageSignature(item){
  return JSON.stringify([item.role,item.kind,item.team_meta?.kind,item.phase,item.request_id,item.timestamp,item.text]);
}

function isOptimisticEcho(item,optimisticMeta){
  return (item.role==='user'||item.kind==='system_trigger')&&optimisticMeta.some(({requestId,text,system_trigger})=>item.request_id
    ?item.request_id===requestId
    :item.role==='user'&&system_trigger!==true&&!String(requestId||'').startsWith('workflow_')&&!!text&&typeof item.text==='string'&&item.text.includes(text));
}

function precedingDesignReplyText(groups,nodes,index){
  for(let i=index-1;i>=0;i--){
    const group=groups[i],item=group.items?.[0];
    if(!item||group.conflictProcess||group.deployProcess||item.worktree_conflict_child||
      item.worktree_conflict_trigger||item.worktree_deploy_child)return '';
    if(item.kind==='compaction'&&group.items.every(entry=>entry.kind==='compaction'))continue;
    const kind=item.team_meta?.kind||item.kind;
    if(kind==='checkpoint'&&item.team_meta?.checkpoint_kind==='service_restart'&&nodes[i]?.hidden)continue;
    if(item.role!=='assistant'||item.phase!=='final_answer'||group.questionPrompt||
      group.processLike||group.orchestration||item.team_meta?.is_intermediate===true||nodes[i]?.hidden||
      teamConversationCards.has(kind)||teamOrchestrationBoundaries.has(kind)||
      teamOrchestrationBoundaries.has(item.kind)||teamProcessKinds.has(item.kind))return '';
    return String(item.text||'').trim();
  }
  return '';
}

function syncWorktreeConflictConversation(task){
  const previous=lastConversationRender;
  if(!previous||previous.id!==task?.session_id||!serverMessages.length||
    (typeof selectionGeneration!=='undefined'&&previous.generation!==selectionGeneration))return;
  const status=worktreeConflictStatus(task);
  if((status.running||previous.conflict.length)&&JSON.stringify(status)!==previous.conflictStatus)renderConversation();
}

function renderConversation(opts = {}){
  if(!selected)return;
  const windowStart = typeof serverWindowStart === 'number' && serverWindowStart > 0 ? serverWindowStart : 0;
  const currentTask=tasks.find(x=>x.session_id===selected);
  const conflictStatus=worktreeConflictStatus(currentTask);
  const conflictRunning=conflictStatus.running;
  if(typeof reconcileTeamGateFromMessages==='function'&&reconcileTeamGateFromMessages(currentTask)){
    if(typeof saveSessionListSnapshot==='function')saveSessionListSnapshot();
    renderTeamGateRulingState(selected);
  }else if(typeof renderTeamFlowBar==='function')renderTeamFlowBar(currentTask);
  const provider=selectedProvider();
  if(provider&&messageNodes.labelProvider!==provider){messageNodes.clear();messageNodes.labelProvider=provider}
  conversationScroller.beforeRender();
  messages.className='conversation-inner'+(finalOnly?' final-only-mode':'');
  const groups=[];
  for(const [index,rawItem] of serverMessages.entries()){
    if(rawItem.watch_silent_in_progress===true)continue;
    const kind=rawItem.team_meta?.kind||rawItem.kind;
    const isTeamCard=teamConversationCards.has(kind);
    const hiddenRestartCheckpoint=isHistoricalServiceRestartCheckpoint(rawItem,currentTask);
    const boundary=!hiddenRestartCheckpoint&&(teamOrchestrationBoundaries.has(kind)||teamOrchestrationBoundaries.has(rawItem.kind)||
      rawItem.team_meta?.event==='l4_archive_blocked');
    const questionPrompt=typeof isQuestionPromptBubble==='function'&&isQuestionPromptBubble(rawItem);
    const confirmation=kind==='user_confirmation'||rawItem.kind==='user_confirmation';
    const conflictProcess=rawItem.worktree_conflict_child===true?rawItem.worktree_conflict_group||'conflict:default'
      :confirmation&&groups.at(-1)?.conflictProcess;
    const deployChild=rawItem.worktree_deploy_child===true;
    const batchProcess=deployChild&&currentTask?.is_repo_integrator===true&&
      (rawItem.batch_id||rawItem.batch_seq);
    const deployProcess=deployChild&&rawItem.role!=='user'&&!isWorktreeDeployFinal(rawItem)&&
      (batchProcess?'batch:'+batchProcess:rawItem.worktree_deploy_group||'deploy:'+rawItem.worktree_deploy_session_id);
    let item=rawItem;
    if(isTeamCard&&(rawItem.team_meta?.kind!==kind||
      (kind==='gate'&&rawItem.team_meta?.gate_verdict==null&&rawItem.gate_verdict!=null))){
      item={...rawItem,team_meta:{...rawItem.team_meta,kind,gate_verdict:rawItem.team_meta?.gate_verdict??rawItem.gate_verdict}};
    }else if(!isTeamCard&&rawItem.role==='assistant'&&boundary){
      item={...rawItem,phase:'final_answer',team_meta:rawItem.team_meta?.is_intermediate
        ?{...rawItem.team_meta,is_intermediate:false}:rawItem.team_meta};
    }else if(!deployChild&&kind==='role_reply'&&!questionPrompt&&rawItem.phase!=='final_answer'){
      item={...rawItem,phase:'final_answer'};
    }
    if(conflictProcess||deployChild){
      const conflictInteraction=!!conflictProcess&&rawItem.worktree_conflict_trigger!==true&&(questionPrompt||confirmation);
      const processEntryOnly=!!(deployProcess||conflictProcess)&&!isTeamCard&&!boundary&&!questionPrompt&&
        item.role==='assistant'&&item.phase!=='final_answer'&&!item.images?.length&&
        item.worktree_conflict_trigger!==true&&!item.team_meta?.changed_files?.length&&!item.next_step?.active;
      groups.push({key:'server-'+(windowStart+index),start:windowStart+index,conflictProcess,conflictInteraction,deployProcess,processEntryOnly,
        batchSeq:batchProcess&&item.batch_seq,batchKind:item.batch_kind,items:[item]});
      continue
    }
    const orchestration=isTeamOrchestrationItem(item,questionPrompt,currentTask);
    const process=!isTeamCard&&!questionPrompt&&item.role==='assistant'&&item.phase!=='final_answer',replySource=process?((item.reply_source==='cli'||item.via_cli)?'cli':'app'):null,teamRoleKey=item.team_meta?.role_id||'',last=groups.at(-1);
    if(item.kind==='compaction'&&last?.process)last.items.push(item);
    else if(process&&last?.process&&last.replySource===replySource&&(last.teamRoleKey||'')===teamRoleKey){
      last.items.push(item);
      last.orchestration=last.orchestration||orchestration;
    }else{
      const processLike=process||(!questionPrompt&&!boundary&&item.role!=='user'&&teamProcessKinds.has(kind));
      groups.push({key:'server-'+(windowStart+index),start:windowStart+index,process,processLike,orchestration,replySource,teamRoleKey,questionPrompt,hiddenRestartCheckpoint,items:[item]});
    }
  }
  const lastServerGroup=groups.findLast(group=>!group.hiddenRestartCheckpoint&&group.items[0]?.kind!=='compaction');
  const activeFollowupForConv=(typeof followup!=='undefined'&&followup&&!(typeof isStaleFollowup==='function'&&isStaleFollowup(currentTask,followup)))?followup:null;
  const lastRawMessage=serverMessages.at(-1);
  const silentReqId=lastRawMessage?.watch_silent_request_id||lastRawMessage?.request_id||'';
  const activeReqId=activeFollowupForConv?.client_request_id||'';
  const silentWatchRunning=lastRawMessage?.watch_silent_in_progress===true&&
    (!activeReqId||(!!silentReqId&&activeReqId===silentReqId));
  const sessionRunning=!silentWatchRunning&&conversationIsRunning(currentTask,activeFollowupForConv?.status||null);
  const SETTLED_STATES=new Set(['failed','canceled','uncertain','moved']);
  const parseMsgTimeSec=ts=>{
    if(typeof ts==='number')return Number.isFinite(ts)&&ts>0?(ts>1e11?ts/1000:ts):0;
    if(ts instanceof Date){const ms=ts.getTime();return Number.isFinite(ms)&&ms>0?ms/1000:0}
    if(typeof ts==='string'){
      const raw=ts.trim();
      if(!raw)return 0;
      if(/^\d+(?:\.\d+)?$/.test(raw)){
        const num=Number(raw);
        return Number.isFinite(num)&&num>0?(num>1e11?num/1000:num):0
      }
      const ms=Date.parse(raw);
      return Number.isFinite(ms)&&ms>0?ms/1000:0
    }
    return 0
  };
  let nextRealServerTime=0;
  for(let i=groups.length-1;i>=0;i--){
    let t=0;
    for(const m of groups[i].items||[]){
      t=parseMsgTimeSec(m?.timestamp);
      if(t>0)break
    }
    groups[i].time=t;
    groups[i].nextRealTime=t>=1e9?t:nextRealServerTime;
    if(t>=1e9)nextRealServerTime=t
  }
  let latestUserTimeSec=0;
  for(const m of serverMessages){
    if(m?.role==='user'&&m.worktree_conflict_child!==true&&m.worktree_deploy_child!==true&&
      m.team_meta?.kind!=='user_confirmation'&&m.kind!=='user_confirmation'&&m.kind!=='system_trigger'){
      const ut=parseMsgTimeSec(m?.timestamp);
      if(ut>latestUserTimeSec)latestUserTimeSec=ut;
    }
  }
  const optimistic=optimisticItems(selected);
  const optimisticMeta=optimistic.map(({requestId,text,system_trigger})=>({requestId,text,system_trigger}));
  for(const item of optimistic){
    if(!SETTLED_STATES.has(item.state)&&item.system_trigger!==true&&!String(item.requestId||'').startsWith('workflow_')){
      const ot=parseMsgTimeSec(item.createdAt);
      if(ot>latestUserTimeSec)latestUserTimeSec=ot;
    }
  }
  try{globalThis.Tatai?.approvals?.setLatestUserMessageTime?.(selected,latestUserTimeSec)}catch(e){}
  // Settled follow-ups stay at their chronological position; active in-flight ones stay at the end.
  // Only hide follow-ups that the queue panel actually displays.
  const queuedIds=typeof currentQueuedItems==='function'&&$('queued-panel')
    ?new Set(currentQueuedItems(currentTask).map(item=>item.request_id)):null;
  for(const item of optimistic){
    if(queuedIds?.has(item.requestId))continue;
    const group={key:'pending-'+item.requestId,optimistic:item};
    const itemTime=parseMsgTimeSec(item.createdAt);
    if(!SETTLED_STATES.has(item.state)){
      const at=itemTime>0?groups.findIndex(other=>other.optimistic&&!SETTLED_STATES.has(other.optimistic.state)&&parseMsgTimeSec(other.optimistic.createdAt)>itemTime):-1;
      groups.splice(at<0?groups.length:at,0,group);
      continue
    }
    const base=Number.isInteger(item.baselineCount)?item.baselineCount:null;
    let at=groups.findIndex(other=>{
      if(other.optimistic){
        const otherTime=parseMsgTimeSec(other.optimistic.createdAt);
        if(!SETTLED_STATES.has(other.optimistic.state)){
          if(itemTime>=1e9&&otherTime>=1e9&&otherTime<itemTime)return false;
          return true
        }
        if(otherTime>0&&itemTime>0&&otherTime!==itemTime)return otherTime>itemTime;
        const otherBase=Number.isInteger(other.optimistic.baselineCount)?other.optimistic.baselineCount:Infinity;
        return otherBase>(base===null?Infinity:base)
      }
      if(other.start!==undefined){
        const gTime=other.time||0;
        if(itemTime>=1e9&&gTime>=1e9){
          if(Math.abs(gTime-itemTime)<=1)return base!==null?other.start>=base:gTime>itemTime;
          return gTime>itemTime
        }
        if(itemTime>=1e9&&other.nextRealTime>=1e9&&other.nextRealTime<itemTime-1)return false;
        return base!==null&&other.start>=base
      }
      return false
    });
    const conflictGroup=groups[at-1]?.conflictProcess;
    if(conflictGroup)while(groups[at]?.conflictProcess===conflictGroup)at++;
    groups.splice(at<0?groups.length:at,0,group)
  }
  let nodes=[];
  const keep=new Set();
  const extraLastMs=typeof latestServerMessageMs==='function'?latestServerMessageMs(currentTask):0;
  const liveStaleSec=sessionRunning&&typeof runningStaleSeconds==='function'?runningStaleSeconds(currentTask,Date.now(),extraLastMs):0;
  const liveSubagents=sessionRunning&&!conflictRunning&&typeof activeSubagentsOf==='function'?activeSubagentsOf(currentTask):[];
  const liveMetricsInfo=sessionRunning&&!conflictRunning&&typeof liveTurnMetricsInfo==='function'?liveTurnMetricsInfo(currentTask,Date.now()):null;
  const liveMetricsText=liveMetricsInfo?.text||'';
  const liveMetricsTitle=liveMetricsInfo?.title||'';
  let attachedLiveSubagents=false;
  let hasLiveProcess=false;
  const business=[],conflict=[],visibleServerSigs=[],visibleServerItems=[];
  let visibleTail=null,visibleTailCount=0;
  for(const [index,group] of groups.entries()){
    keep.add(group.key);
    const checkpoint=group.items?.[0]?.team_meta;
    const renderContext=checkpoint?.kind==='checkpoint'&&checkpoint.checkpoint_kind==='design_confirm'&&
      !group.conflictProcess&&!group.items[0].worktree_deploy_child
      ?{precedingReplyText:precedingDesignReplyText(groups,nodes,index)}:null;
    const isLive=!!(group.process&&sessionRunning&&!conflictRunning&&group===lastServerGroup);
    if(!group.optimistic&&!group.hiddenRestartCheckpoint&&!(group.conflictProcess&&!group.conflictInteraction)&&(!finalOnly||!group.process||isLive)){
      const first=group.items[0];
      visibleServerSigs.push(conversationMessageSignature(first));
      visibleServerItems.push(first);
      visibleTail=group.items.at(-1);
      visibleTailCount=group.items.length;
    }
    if(isLive)hasLiveProcess=true;
    const staleSec=isLive?liveStaleSec:0;
    const groupSubs=isLive?liveSubagents:[];
    if(isLive&&groupSubs.length)attachedLiveSubagents=true;
    const teamPauseSig = currentTask?.team
      ? `${currentTask.team.status || ''}:${currentTask.team.checkpoint?.checkpoint_id || ''}:${currentTask.team.checkpoint?.kind || ''}`
      : '';
    const turnSignatures=group.conflictProcess&&!group.conflictInteraction?conflict:business;
    const signatures=(group.items||[group.optimistic]).map(item=>{
      const base=JSON.stringify(item,(key,value)=>conversationUploadFields.has(key)?undefined:value);
      turnSignatures.push(base);
      if(item?.team_meta?.kind!=='checkpoint')return base;
      const replySig=renderContext?JSON.stringify(renderContext.precedingReplyText):'';
      return `${base}|cp:${teamPauseSig}${replySig?'|preceding:'+replySig:''}`;
    });
    let cached=messageNodes.get(group.key);
    if(cached&&JSON.stringify(cached.signatures)===JSON.stringify(signatures)){
      if(!sessionRunning||group!==lastServerGroup){
        for(const bar of cached.node.querySelectorAll('[data-svg-preview-pending]'))showSvgVisualFailure(bar);
      }
      if(group.process)updateProcessSummary(cached.node,group.items,group.replySource,isLive,staleSec,groupSubs,isLive?liveMetricsText:'',isLive?liveMetricsTitle:'');
      cached.node.hidden=!!group.hiddenRestartCheckpoint;
      nodes.push(cached.node);
      continue
    }
    if(cached&&group.process&&cached.signatures.length<=signatures.length&&cached.signatures.every((sig,index)=>sig===signatures[index])){
      const entries=cached.node.querySelector('.process-list');
      for(const [offset,item] of group.items.slice(cached.signatures.length).entries())entries.append(processEntry(item,group.key+'-'+(cached.signatures.length+offset)));
      updateProcessSummary(cached.node,group.items,group.replySource,isLive,staleSec,groupSubs,isLive?liveMetricsText:'',isLive?liveMetricsTitle:'');
      cached.signatures=signatures;
    }else{
      const open=cached?.node.querySelector('.process-details')?.open;
      const teamStepOpen=cached?.node.tagName==='DETAILS'?cached.node.open:cached?.node.querySelector('.team-step-details')?.open;
      const triggerDetails=cached?.node.querySelector('.system-trigger-details');
      const node=group.optimistic?optimisticNode(group.optimistic):group.processEntryOnly
        ?processEntry(group.items[0],group.key):messageNode(group.items[0],group.key,renderContext);
      if(group.process){
        for(const [offset,item] of group.items.slice(1).entries())node.querySelector('.process-list').append(processEntry(item,group.key+'-'+(offset+1)));
        if(open!==undefined)node.querySelector('.process-details').open=open;
        updateProcessSummary(node,group.items,group.replySource,isLive,staleSec,groupSubs,isLive?liveMetricsText:'',isLive?liveMetricsTitle:'')
      }else if(teamStepOpen!==undefined){
        const nextDetails=node.tagName==='DETAILS'?node:node.querySelector('.team-step-details');
        if(nextDetails)nextDetails.open=teamStepOpen;
      }
      if(triggerDetails){
        const nextDetails=node.querySelector('.system-trigger-details');
        if(nextDetails?.dataset.foldKey===triggerDetails.dataset.foldKey)nextDetails.open=triggerDetails.open;
      }
      node.dataset.scrollKey=group.key;
      cached={node,signatures};
      messageNodes.set(group.key,cached);
    }
    if(group.process){
      const details=cached.node.querySelector('.process-details');
      const foldedEvents=cached.node.querySelector('.folded-compactions');
      const events=group.items.filter(item=>item.kind==='compaction');
      if(events.length){
        const holder=foldedEvents||document.createElement('div');
        holder.className='folded-compactions';
        holder.replaceChildren(...events.map(compactionEventNode));
        if(!foldedEvents)details.parentNode.insertBefore(holder,details.nextSibling);
      }
    }
    cached.node.hidden=!!group.hiddenRestartCheckpoint;
    nodes.push(cached.node);
  }
  let entries;
  if(groups.some(group=>group.orchestration||group.deployProcess||group.conflictProcess)){
    // An explanation or a submitted card reply can interrupt the stream while the team still runs.
    const liveGroup=currentTask?.team?.enabled&&sessionRunning&&!conflictRunning&&currentTask.team.status==='running'?groups.findLast(group=>{
      const first=group.items?.[0];
      return first&&!group.hiddenRestartCheckpoint&&first.kind!=='compaction'&&first.team_meta?.kind!=='user_confirmation'&&
        (!group.questionPrompt||first.phase==='final_answer');
    }):null;
    entries=groupConversationFolds(groups,nodes,liveGroup,keep,currentTask);
  }else entries=groups.map((group,index)=>({node:nodes[index],groups:[group]}));
  nodes=foldAutonomousCycles(entries,keep,currentTask);
  if(sessionRunning&&liveSubagents.length&&!attachedLiveSubagents&&typeof subagentLiveCardNode==='function'){
    const subKey='live-subagents';
    keep.add(subKey);
    const subSig=JSON.stringify(liveSubagents);
    let cached=messageNodes.get(subKey);
    if(cached&&cached.signatures===subSig){
      nodes.push(cached.node)
    }else{
      const node=cached?.node||subagentLiveCardNode(liveSubagents);
      if(cached?.node&&typeof syncSubagentLiveList==='function')syncSubagentLiveList(node.querySelector?.('.bubble')||node,liveSubagents);
      node.dataset.scrollKey=subKey;
      cached={node,signatures:subSig};
      messageNodes.set(subKey,cached);
      nodes.push(node)
    }
  }
  if(sessionRunning&&!hasLiveProcess&&!liveSubagents.length&&liveMetricsText&&typeof liveThinkingCardNode==='function'){
    const thinkKey='live-thinking';
    keep.add(thinkKey);
    let cached=messageNodes.get(thinkKey);
    if(cached?.node){
      if(typeof updateLiveThinkingCard==='function')updateLiveThinkingCard(cached.node,liveMetricsText,liveMetricsTitle);
      nodes.push(cached.node)
    }else{
      const node=liveThinkingCardNode(liveMetricsText,liveMetricsTitle);
      node.dataset.scrollKey=thinkKey;
      cached={node,signatures:thinkKey};
      messageNodes.set(thinkKey,cached);
      nodes.push(node)
    }
  }
  if(!nodes.length)nodes.push(empty(uiText('conversation.empty','还没有可显示的文字消息。')));
  let businessNodeIndex=0;
  const conflictView=[conflictRunning];
  for(const node of nodes){
    if(node.classList?.contains?.('worktree-conflict-process')){
      node.dataset.viewportKey=node.dataset.foldKey;
      conflictView.push(node.dataset.state);
    }else if(node.classList?.contains?.('autonomous-cycle-group')){
      node.dataset.viewportKey=node.dataset.foldKey;
    }else if(node.dataset){
      node.dataset.viewportKey='business:'+businessNodeIndex++;
    }
  }
  if((typeof hasOlderMessages!=='undefined'&&hasOlderMessages)||windowStart>0){
    keep.add('older-messages-bar');
    let cached=messageNodes.get('older-messages-bar');
    if(!cached){
      const node=document.createElement('div');
      node.className='older-messages-bar';
      node.dataset.scrollKey='older-messages-bar';
      const button=document.createElement('button');
      button.type='button';
      button.addEventListener('click',()=>requestOlderConversationMessages());
      node.append(button);
      cached={node,button};
      messageNodes.set('older-messages-bar',cached);
    }
    cached.node.dataset.scrollAnchor='ignore';
    syncOlderConversationButton(cached,windowStart);
    nodes.unshift(cached.node);
  }
  syncConversationChildren(messages,nodes);
  for(const key of messageNodes.keys())if(!keep.has(key))messageNodes.delete(key);
  const previous=lastConversationRender;
  const generation=typeof selectionGeneration==='undefined'?null:selectionGeneration;
  const sameMessages=(before,after)=>before.length===after.length&&before.every((sig,index)=>sig===after[index]);
  const conflictStatusSignature=JSON.stringify(conflictStatus);
  const sameView=previous?.id===selected&&previous.generation===generation&&previous.finalOnly===finalOnly&&previous.provider===provider;
  const preserveViewport=!!(sameView&&business.length&&sameMessages(previous.business,business)&&
    (previous.preserveViewport||!sameMessages(previous.conflict,conflict)||
      !sameMessages(previous.conflictView,conflictView)));
  const tailContentSig=visibleTail?visibleTailCount+':'+JSON.stringify(visibleTail,(key,value)=>
    conversationTailMetadata.has(key)||conversationUploadFields.has(key)?undefined:value):null;
  let hasNewMessages=false;
  if(sameView&&!preserveViewport){
    const prevSigs=previous.visibleServerSigs;
    if(visibleServerSigs.length>prevSigs.length){
      const prevTail=prevSigs.at(-1),prevTailIndex=prevSigs.length-1;
      const samePrefix=prevSigs.every((sig,index)=>index===prevTailIndex||sig===visibleServerSigs[index]);
      let appendStart=visibleServerSigs.length;
      if(samePrefix&&visibleServerSigs[prevTailIndex]===prevTail){
        // A retained prefix can be followed by a byte-identical reply.
        appendStart=prevSigs.length;
      }else if(visibleServerSigs.at(-1)!==prevTail){
        const oldTailIndex=visibleServerSigs.lastIndexOf(prevTail);
        if(oldTailIndex>=0)appendStart=oldTailIndex+1;
        // The old tail can finish streaming in the same response as an append.
        else if(samePrefix&&tailContentSig!==previous.tailContentSig)appendStart=prevSigs.length;
      }
      hasNewMessages=visibleServerItems.slice(appendStart).some(item=>!isOptimisticEcho(item,previous.optimisticMeta));
    }else if(visibleServerSigs.length===prevSigs.length&&visibleTail){
      hasNewMessages=tailContentSig!==previous.tailContentSig&&!isOptimisticEcho(visibleTail,previous.optimisticMeta);
    }
  }
  lastConversationRender={id:selected,generation,provider,finalOnly,business,conflict,conflictView,
    conflictStatus:conflictStatusSignature,preserveViewport,visibleServerSigs,tailContentSig,optimisticMeta};
  if(selected&&typeof renderComposer==='function')renderComposer(currentTask);
  if(opts.windowReset===true)conversationScroller.latest();
  else if(opts.prependOlder===true)conversationScroller.afterRender({preserveViewport:false,keepAnchor:true,hasNewMessages:false});
  else conversationScroller.afterRender({preserveViewport,hasNewMessages});
  if(opts.windowReset!==true&&opts.prependOlder!==true)scrollToPendingWorktreeBatch();
  if(typeof applyChatSearch==='function')applyChatSearch({preserveIndex:true,scroll:false});
  scheduleAutoOlderBackfill(preserveViewport,opts.prependOlder===true);
}

// Loading/retry changes need only a button update, not a transcript signature scan.
function syncOlderConversationButton(cached,windowStart=typeof serverWindowStart==='number'?serverWindowStart:0){
  if(!cached?.button)return false;
  const loading=typeof loadingOlderMessages!=='undefined'&&loadingOlderMessages;
  const error=typeof olderMessagesError!=='undefined'&&olderMessagesError;
  const label=loading?'正在加载更早消息…':error?'加载失败，点击重试':('查看更早消息（还有 '+windowStart+' 条）');
  if(cached.button.textContent!==label)cached.button.textContent=label;
  if(cached.button.disabled!==!!loading)cached.button.disabled=!!loading;
  const title=error?String(error):'';
  if(cached.button.title!==title)cached.button.title=title;
  return true;
}

function requestOlderConversationMessages(){
  if(typeof loadOlderMessages!=='function')return;
  const id=selected,generation=typeof selectionGeneration!=='undefined'?selectionGeneration:null;
  const job=loadOlderMessages();
  if(!syncOlderConversationButton(messageNodes.get('older-messages-bar')))renderConversation();
  return Promise.resolve(job).finally(()=>{
    if(selected===id&&(typeof selectionGeneration==='undefined'||selectionGeneration===generation))
      syncOlderConversationButton(messageNodes.get('older-messages-bar'));
  });
}

// Only a deliberate reader on a scrollable page can request older history.
if(typeof conversation!=='undefined'&&typeof conversation.addEventListener==='function'){
  conversation.addEventListener('scroll',()=>{
    const conv=conversation;
    if(typeof hasOlderMessages==='undefined'||!hasOlderMessages||
      (typeof loadingOlderMessages!=='undefined'&&loadingOlderMessages)||
      (typeof olderMessagesError!=='undefined'&&olderMessagesError)||
      typeof conversationScroller==='undefined'||typeof conversationScroller.isFollowing!=='function'||
      conversationScroller.isFollowing()||conv.scrollHeight<=conv.clientHeight+24||conv.scrollTop>120)return;
    requestOlderConversationMessages();
  },{passive:true});
}

const markedReadStamps=new Map();
const markedViewedStamps=new Map();
const viewingIds=new Map();
const READ_SETTLE_MS=5000;
let scopedReadChannel;

function readScope(){
  return typeof activeComputerScope==='function'?activeComputerScope():''
}

function readMatches(task,entry){
  return !!task&&task.status===entry.status&&(task.content_stamp||null)===entry.stamp
}

function viewedTaskActivityAt(task){return Number(task?.last_activity_at||task?.updated_at||0)}
function viewedMatches(task,entry){
  if(entry.activityAt===undefined)return readMatches(task,entry);
  const act=viewedTaskActivityAt(task);
  return readMatches(task,entry)&&(act===entry.activityAt||(entry.activityAt>0&&act>0&&act<=entry.activityAt))
}
let selectedViewIntent=null;
let mobileViewedReconcile=null;
function clearSelectedViewIntent(){selectedViewIntent=null}
function setSelectedViewIntent(id,{explicit=false}={}){
  selectedViewIntent=id?{id,scope:readScope(),generation:selectionGeneration,mode:explicit?'explicit':'passive',
    pendingInitialView:explicit,staleRetries:0}:null
}
function isDetailViewVisible(){
  return !(typeof isShareGuest==='function'&&isShareGuest())&&!draft&&!!selected&&
    globalThis.document?.visibilityState!=='hidden'&&
    (!(typeof isMobileLayout==='function'&&isMobileLayout())||!!$('shell')?.classList?.contains?.('mobile-detail'))
}
function isConversationReadyForViewed(task){
  return !syncFailed&&shownRevision>=0&&(task?.content_stamp?shownStamp===task.content_stamp:
    !(typeof messagesLoading!=='undefined'&&messagesLoading)&&!(typeof sessionInitialSyncPending!=='undefined'&&sessionInitialSyncPending))
}
function selectedViewIntentMatches(id){
  return !!selectedViewIntent&&selectedViewIntent.id===id&&selectedViewIntent.scope===readScope()&&selectedViewIntent.generation===selectionGeneration
}
function hasActiveViewingAuthority(id){
  return isDetailViewVisible()&&((typeof isMobileLayout==='function'&&isMobileLayout())||
    (selectedViewIntentMatches(id)&&selectedViewIntent.pendingInitialView))
}
function settleSelectedViewIntent(id,scope=readScope(),generation=typeof selectionGeneration==='number'?selectionGeneration:null){
  if(selectedViewIntent&&selectedViewIntent.id===id&&selectedViewIntent.scope===scope&&selectedViewIntent.generation===generation){
    selectedViewIntent.pendingInitialView=false;selectedViewIntent.staleRetries=0
  }
}
function settleStableSelectedViewIntent(task){
  if((typeof isMobileLayout==='function'&&isMobileLayout())||(typeof tasksHydratedFromCache!=='undefined'&&tasksHydratedFromCache))return;
  if(task&&(!task.unread||task.unread_viewed)&&typeof taskNeedsLiveMessageSync==='function'&&
    !taskNeedsLiveMessageSync(task)&&isConversationReadyForViewed(task))settleSelectedViewIntent(selected)
}
function syncSelectedViewedState(){
  if(!isDetailViewVisible()||!hasActiveViewingAuthority(selected))return;
  const task=tasks.find(item=>item.session_id===selected);
  if(task?.unread&&!task.unread_viewed&&isConversationReadyForViewed(task))void markViewed(selected)
}
function activateConversationViewing(){
  if((typeof isMobileLayout==='function'&&isMobileLayout())||!isDetailViewVisible())return;
  const task=tasks.find(item=>item.session_id===selected);
  if(task?.unread&&!task.unread_viewed&&isConversationReadyForViewed(task)){
    setSelectedViewIntent(selected,{explicit:true});syncSelectedViewedState()
  }
}
if(typeof $==='function'){
  for(const event of ['pointerdown','wheel','touchstart'])$('conversation')?.addEventListener?.(event,activateConversationViewing,{passive:true});
  $('prompt')?.addEventListener?.('focus',activateConversationViewing)
}

function applyMarkedReadStamps(items,scope=readScope(),authoritative=true,startedAt=Date.now()){
  for(const [key,entry] of markedReadStamps){
    if(entry.scope===scope&&entry.settled&&startedAt>=entry.expiresAt)markedReadStamps.delete(key);
  }
  const reads=items.map(task=>{
    if(!task)return task;
    const key=scope+task.session_id;
    const entry=markedReadStamps.get(key);
    if(!entry)return task;
    if(authoritative&&entry.settled&&(!readMatches(task,entry)||!task.unread)){
      markedReadStamps.delete(key);
      return task
    }
    return task.unread&&readMatches(task,entry)?{...task,unread:false,unread_viewed:false}:task
  });
  return applyMarkedViewedStamps(reads,scope,authoritative,startedAt)
}

function applyMarkedViewedStamps(items,scope=readScope(),authoritative=true,startedAt=Date.now()){
  return items.map(task=>{
    if(!task)return task;
    const key=scope+task.session_id;
    const entry=markedViewedStamps.get(key);
    if(!entry)return task;
    const matches=viewedMatches(task,entry);
    if(authoritative&&startedAt>=entry.openedAt&&(
      !matches||!task.unread||task.unread_viewed||(entry.confirmed&&startedAt>=entry.expiresAt)
    )){
      markedViewedStamps.delete(key);
      return task
    }
    return task.unread&&matches&&!task.unread_viewed?{...task,unread_viewed:true}:task
  })
}

function confirmedViewedSnapshot(task,scope=readScope()){
  if(!task?.unread)return task?.unread_viewed?{...task,unread_viewed:false}:task;
  const entry=markedViewedStamps.get(scope+task.session_id);
  return entry&&viewedMatches(task,entry)&&!task.unread_viewed?{...task,unread_viewed:true}:task
}

function confirmedReadSnapshot(task,scope=readScope()){
  const entry=task&&markedReadStamps.get(scope+task.session_id);
  if(!entry||!readMatches(task,entry))return confirmedViewedSnapshot(task,scope);
  return {...task,unread:entry.settled?false:entry.wasUnread,unread_viewed:!entry.settled&&entry.wasViewed}
}

function redrawMarkedViews(){
  if(typeof renderListPreservingTitleInput==='function')renderListPreservingTitleInput();
  else if(typeof renderList==='function')renderList()
}

function rememberViewed(task,scope){
  const entry={scope,id:task.session_id,stamp:task.content_stamp||null,status:task.status,activityAt:viewedTaskActivityAt(task),
    openedAt:Date.now(),expiresAt:Infinity,confirmed:false,needsSync:true};
  markedViewedStamps.set(scope+task.session_id,entry);
  task.unread_viewed=true;
  if(typeof updateComputerSnapshotTask==='function'){
    updateComputerSnapshotTask(scope,task.session_id,item=>{
      if(item.unread&&viewedMatches(item,entry))item.unread_viewed=true
    })
  }
  if(typeof saveSessionListSnapshot==='function')saveSessionListSnapshot();
  redrawMarkedViews();
  return entry
}

function redrawMarkedReads(){
  if(typeof syncActiveComputerMetrics==='function')syncActiveComputerMetrics();
  redrawMarkedViews();
  if(typeof showTask==='function')showTask()
}

function syncScopedSessionReads(){
  if(scopedReadChannel||typeof BroadcastChannel!=='function')return scopedReadChannel;
  try{
    const channel=new BroadcastChannel('tatai.scoped-read-sync');
    channel.unref?.();
    channel.onmessage=({data})=>{
      if(data?.scope!==readScope()||typeof data.id!=='string')return;
      const task=tasks.find(item=>item.session_id===data.id);
      const key=data.scope+data.id;
      if(data.kind==='viewed'){
        if(viewedMatches(task,data)&&task.unread&&!task.unread_viewed){
          const entry=rememberViewed(task,data.scope);
          entry.confirmed=true;entry.needsSync=false;entry.expiresAt=Date.now()+READ_SETTLE_MS
        }
        return
      }
      if(readMatches(task,data)&&task.unread&&!markedReadStamps.has(key)){
        const {scope,stamp,status}=data;
        markedReadStamps.set(key,{scope,stamp,status,settled:true,expiresAt:Date.now()+READ_SETTLE_MS});
        markedViewedStamps.delete(key);
        task.unread=false;
        task.unread_viewed=false;
        redrawMarkedReads()
      }
      if(typeof kick==='function')kick()
    };
    scopedReadChannel=channel
  }catch(e){}
  return scopedReadChannel
}

function revokeViewedEntry(key,entry){
  if(markedViewedStamps.get(key)!==entry)return;
  markedViewedStamps.delete(key);
  if(entry.scope===readScope()){
    const task=tasks.find(item=>item.session_id===entry.id);
    if(viewedMatches(task,entry))task.unread_viewed=false
  }
  if(typeof updateComputerSnapshotTask==='function')updateComputerSnapshotTask(entry.scope,entry.id,item=>{
    if(viewedMatches(item,entry))item.unread_viewed=false
  });
  if(typeof saveSessionListSnapshot==='function')saveSessionListSnapshot();
  if(entry.scope===readScope())redrawMarkedViews()
}
async function markViewed(id,{retry=false}={}){
  if(typeof isShareGuest==='function'&&isShareGuest())return;
  const task=tasks.find(item=>item.session_id===id),scope=readScope(),key=scope+id;
  const generation=typeof selectionGeneration==='number'?selectionGeneration:null;
  let entry=markedViewedStamps.get(key);
  if(!task?.unread||(!retry&&task.unread_viewed))return;
  const pending=viewingIds.get(key);
  if(pending&&viewedMatches(task,pending))return;
  if(retry){if(!entry?.needsSync||!viewedMatches(task,entry))return}
  else entry=rememberViewed(task,scope);
  viewingIds.set(key,entry);
  let reconcile=false;
  try{
    const response=await fetch('/api/sessions/'+id+'/viewed',{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:entry.stamp?JSON.stringify({content_stamp:entry.stamp}):'{}',signal:globalThis.AbortSignal?.timeout?.(20000)
    });
    if(response?.status===404){
      entry.needsSync=false;entry.legacyUnsupported=true;entry.expiresAt=Infinity;
      settleSelectedViewIntent(id,scope,generation);return
    }
    if(!response?.ok)throw Error('HTTP '+response?.status);
    let data={};
    if(typeof response.text==='function'){
      const body=await response.text();
      try{data=JSON.parse(body)}catch(e){/* Legacy peers may return an empty or non-JSON 200. */}
    }else if(typeof response.json==='function'){
      try{data=await response.json()}catch(e){/* Legacy empty 200 response. */}
    }
    if(data?.unread_viewed===false){
      revokeViewedEntry(key,entry);
      if(data.stale===true&&scope===readScope()&&selected===id&&generation===selectionGeneration&&isDetailViewVisible()){
        let intent=selectedViewIntentMatches(id)?selectedViewIntent:null;
        if(typeof isMobileLayout==='function'&&isMobileLayout()){
          if(!mobileViewedReconcile||mobileViewedReconcile.scope!==scope||mobileViewedReconcile.id!==id||mobileViewedReconcile.generation!==generation){
            mobileViewedReconcile={scope,id,generation,staleRetries:0}
          }
          intent=mobileViewedReconcile
        }
        if(intent&&intent.staleRetries<2){intent.staleRetries++;reconcile=true}
      }
      return
    }
    entry.confirmed=true;entry.needsSync=false;entry.expiresAt=Date.now()+READ_SETTLE_MS;
    // Broadcast only confirmed state; a failed optimistic view must not leak to another tab.
    try{syncScopedSessionReads()?.postMessage({kind:'viewed',scope,id,stamp:entry.stamp,status:entry.status,activityAt:entry.activityAt})}catch(e){}
    settleSelectedViewIntent(id,scope,generation)
  }catch(e){entry.needsSync=true;entry.confirmed=false;entry.expiresAt=Infinity}
  finally{
    if(viewingIds.get(key)===entry)viewingIds.delete(key);
    if(reconcile){
      void (async()=>{
        if(typeof refresh==='function')await refresh();
        if(scope!==readScope()||selected!==id||generation!==selectionGeneration)return;
        if(typeof refreshMessages==='function')await refreshMessages();
        syncSelectedViewedState()
      })().catch(()=>{})
    }
  }
}
function flushPendingViewedSync(){
  const scope=readScope();
  for(const [key,entry] of markedViewedStamps){
    if(entry.scope!==scope||!entry.needsSync)continue;
    const task=tasks.find(item=>item.session_id===entry.id);
    if(!task||!task.unread||!viewedMatches(task,entry)){revokeViewedEntry(key,entry);continue}
    void markViewed(entry.id,{retry:true})
  }
}

function markRead(id,{quiet=false,redraw=true}={}){
  const heldTask=tasks.find(item=>item.session_id===id);
  if(heldTask?._unreadPrefetchHeld&&typeof releaseUnreadPrefetchHold==='function')releaseUnreadPrefetchHold(readScope(),id,heldTask.content_stamp,{cached:false});
  const task=tasks.find(item=>item.session_id===id);
  if(!id||!task)return Promise.resolve(false);
  const scope=readScope(),key=scope+id;
  if(readingIds.has(key))return markedReadStamps.get(key).request;
  const entry={scope,stamp:task.content_stamp||null,status:task.status,
    wasUnread:!!task.unread,wasViewed:!!task.unread_viewed,settled:false};
  const previousViewed=markedViewedStamps.get(key);
  markedViewedStamps.delete(key);
  readingIds.add(key);
  markedReadStamps.set(key,entry);
  task.unread=false;
  task.unread_viewed=false;
  entry.request=(async()=>{
    try{
      const response=await fetch('/api/sessions/'+id+'/read',{
        method:'POST',headers:{'Content-Type':'application/json'},body:'{}',signal:globalThis.AbortSignal?.timeout?.(20000)
      });
      if(!response?.ok)throw Error('HTTP '+response?.status);
      entry.settled=true;
      entry.expiresAt=Date.now()+READ_SETTLE_MS;
      if(typeof updateComputerSnapshotTask==='function'){
        updateComputerSnapshotTask(scope,id,item=>{
          if(readMatches(item,entry)){
            item.unread=false;
            item.unread_viewed=false
          }
        })
      }
      try{syncScopedSessionReads()?.postMessage({scope,id,stamp:entry.stamp,status:entry.status})}catch(e){}
      return true
    }catch(error){
      markedReadStamps.delete(key);
      if(previousViewed&&viewedMatches(task,previousViewed)&&!markedViewedStamps.has(key)){
        markedViewedStamps.set(key,previousViewed)
      }
      if(scope===readScope()){
        const current=tasks.find(item=>item.session_id===id);
        if(readMatches(current,entry)){
          current.unread=entry.wasUnread;
          current.unread_viewed=entry.wasViewed
        }
      }
      if(!quiet){
        const message='标为已读失败，请重试';
        if(typeof reportSessionMutationError==='function')reportSessionMutationError(message,scope);
        else globalThis.Tatai?.toast?.show?.(message,'error')
      }
      return false
    }finally{
      readingIds.delete(key);
      if(redraw&&scope===readScope())redrawMarkedReads()
    }
  })();
  if(redraw)redrawMarkedReads();
  return entry.request
}
