// Rendering the conversation, from the cache or the board, and marking sessions read.

let pendingCacheLoad=null;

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
  serverMessages=entry.messages;
  shownRevision=entry.revision;
  shownStamp=entry.stamp||null;
  if(typeof pruneOptimisticForSelected==='function')pruneOptimisticForSelected(id);
  renderConversation();
  return true
}

function showCachedConversation(id,generation=selectionGeneration){
  const peeked=typeof messageCache!=='undefined'&&typeof messageCache?.peek==='function'?messageCache.peek(id):null;
  if(applyCachedConversation(id,peeked)){
    pendingCacheLoad=null;
    return Promise.resolve(true)
  }
  if(typeof optimisticItems==='function'&&optimisticItems(id).length)renderConversation();
  else messages.replaceChildren(loadingConversationNode('正在加载对话内容…'));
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
      const entry=await Promise.race([
        typeof messageCache!=='undefined'&&typeof messageCache?.load==='function'?messageCache.load(id):Promise.resolve(null),
        new Promise(resolve=>setTimeout(()=>resolve(null),1200)),
      ]);
      if(generation===selectionGeneration&&serverMessages.length===0&&shownRevision<0){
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
  return task?.team?.enabled?task.team.status==='running':task?.status==='running'||['starting','running'].includes(status)
}

function renderConversation(){
  if(!selected)return;
  const currentTask=tasks.find(x=>x.session_id===selected);
  if(typeof renderTeamFlowBar==='function')renderTeamFlowBar(currentTask);
  const provider=selectedProvider();
  if(provider&&messageNodes.labelProvider!==provider){messageNodes.clear();messageNodes.labelProvider=provider}
  conversationScroller.beforeRender();
  messages.className='conversation-inner'+(finalOnly?' final-only-mode':'');
  const groups=[];
  for(const [index,item] of serverMessages.entries()){
    const isTeamCard=['handoff','checkpoint','plan','gate','mode_divider'].includes(item.team_meta?.kind);
    const process=!isTeamCard&&item.role==='assistant'&&item.phase!=='final_answer',replySource=process?((item.reply_source==='cli'||item.via_cli)?'cli':'app'):null,teamRoleKey=item.team_meta?.role_id||'',last=groups.at(-1);
    if(item.kind==='compaction'&&last?.process)last.items.push(item);
    else if(process&&last?.process&&last.replySource===replySource&&(last.teamRoleKey||'')===teamRoleKey)last.items.push(item);
    else groups.push({key:'server-'+index,start:index,process,replySource,teamRoleKey,items:[item]});
  }
  const lastServerGroup=groups.findLast(group=>group.items[0]?.kind!=='compaction');
  const sessionRunning=conversationIsRunning(currentTask,typeof followup!=='undefined'?followup?.status:null);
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
    if(m?.role==='user'){
      const ut=parseMsgTimeSec(m?.timestamp);
      if(ut>latestUserTimeSec)latestUserTimeSec=ut;
    }
  }
  for(const item of optimisticItems(selected)){
    if(!SETTLED_STATES.has(item.state)){
      const ot=parseMsgTimeSec(item.createdAt);
      if(ot>latestUserTimeSec)latestUserTimeSec=ot;
    }
  }
  try{globalThis.Tatai?.approvals?.setLatestUserMessageTime?.(selected,latestUserTimeSec)}catch(e){}
  // Settled follow-ups stay at their chronological position; active in-flight ones stay at the end.
  // Only hide follow-ups that the queue panel actually displays.
  const queuedIds=typeof currentQueuedItems==='function'&&$('queued-panel')
    ?new Set(currentQueuedItems(currentTask).map(item=>item.request_id)):null;
  for(const item of optimisticItems(selected)){
    if(queuedIds?.has(item.requestId))continue;
    const group={key:'pending-'+item.requestId,optimistic:item};
    const itemTime=parseMsgTimeSec(item.createdAt);
    if(!SETTLED_STATES.has(item.state)){
      const at=itemTime>0?groups.findIndex(other=>other.optimistic&&!SETTLED_STATES.has(other.optimistic.state)&&parseMsgTimeSec(other.optimistic.createdAt)>itemTime):-1;
      groups.splice(at<0?groups.length:at,0,group);
      continue
    }
    const base=Number.isInteger(item.baselineCount)?item.baselineCount:null;
    const at=groups.findIndex(other=>{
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
    groups.splice(at<0?groups.length:at,0,group)
  }
  const nodes=[],keep=new Set();
  const extraLastMs=typeof latestServerMessageMs==='function'?latestServerMessageMs(currentTask):0;
  const liveStaleSec=sessionRunning&&typeof runningStaleSeconds==='function'?runningStaleSeconds(currentTask,Date.now(),extraLastMs):0;
  const liveSubagents=sessionRunning&&typeof activeSubagentsOf==='function'?activeSubagentsOf(currentTask):[];
  const liveMetricsInfo=sessionRunning&&typeof liveTurnMetricsInfo==='function'?liveTurnMetricsInfo(currentTask,Date.now()):null;
  const liveMetricsText=liveMetricsInfo?.text||'';
  const liveMetricsTitle=liveMetricsInfo?.title||'';
  let attachedLiveSubagents=false;
  let hasLiveProcess=false;
  for(const group of groups){
    keep.add(group.key);
    const isLive=!!(group.process&&sessionRunning&&group===lastServerGroup);
    if(isLive)hasLiveProcess=true;
    const staleSec=isLive?liveStaleSec:0;
    const groupSubs=isLive?liveSubagents:[];
    if(isLive&&groupSubs.length)attachedLiveSubagents=true;
    const teamPauseSig = currentTask?.team
      ? `${currentTask.team.status || ''}:${currentTask.team.checkpoint?.checkpoint_id || ''}`
      : '';
    const signatures=(group.items||[group.optimistic]).map(item=>{
      const base=JSON.stringify(item,(key,value)=>(key==='file'||key==='preUpload'||key==='_uploadedBlob'||key==='_uploadedType'||key==='_uploadTransport')?undefined:value);
      return item?.team_meta?.kind==='checkpoint'?`${base}|cp:${teamPauseSig}`:base;
    });
    let cached=messageNodes.get(group.key);
    if(cached&&JSON.stringify(cached.signatures)===JSON.stringify(signatures)){
      if(group.process)updateProcessSummary(cached.node,group.items,group.replySource,isLive,staleSec,groupSubs,isLive?liveMetricsText:'',isLive?liveMetricsTitle:'');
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
      const node=group.optimistic?optimisticNode(group.optimistic):messageNode(group.items[0],group.key);
      if(group.process){
        for(const [offset,item] of group.items.slice(1).entries())node.querySelector('.process-list').append(processEntry(item,group.key+'-'+(offset+1)));
        if(open!==undefined)node.querySelector('.process-details').open=open;
        updateProcessSummary(node,group.items,group.replySource,isLive,staleSec,groupSubs,isLive?liveMetricsText:'',isLive?liveMetricsTitle:'')
      }else if(teamStepOpen!==undefined){
        const nextDetails=node.tagName==='DETAILS'?node:node.querySelector('.team-step-details');
        if(nextDetails)nextDetails.open=teamStepOpen;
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
    nodes.push(cached.node);
  }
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
  // Retain existing nodes and loaded images; only insert/remove changed groups.
  let cursor=messages.firstChild;
  for(const node of nodes){
    if(node===cursor)cursor=cursor.nextSibling;else messages.insertBefore(node,cursor)
  }
  while(cursor){const next=cursor.nextSibling;cursor.remove();cursor=next}
  for(const key of messageNodes.keys())if(!keep.has(key))messageNodes.delete(key);
  conversationScroller.afterRender();
  if(typeof applyChatSearch==='function')applyChatSearch({preserveIndex:true,scroll:false});
  if(selected&&typeof renderComposer==='function')renderComposer(currentTask);
}

const markedReadStamps=new Map();

async function markRead(id){
  if(!id)return;
  const inflight=typeof readingIds!=='undefined'?readingIds:null;
  if(inflight?.has(id))return;
  const task=Array.isArray(tasks)?tasks.find(x=>x.session_id===id):null;
  const stamp=task?.content_stamp||null,wasUnread=!!task?.unread;
  inflight?.add(id);
  if(task&&task.unread){
    task.unread=false;
    if(typeof renderList==='function')renderList()
  }
  let ok=false;
  try{
    const response=await fetch('/api/sessions/'+id+'/read',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    ok=!!response?.ok
  }catch(e){}finally{
    inflight?.delete(id)
  }
  const current=Array.isArray(tasks)?tasks.find(x=>x.session_id===id):null;
  if(ok){
    if(stamp)markedReadStamps.set(id,stamp);
    if(typeof broadcastSessionRead==='function')broadcastSessionRead(id,stamp);
    if(current&&current.unread&&(!stamp||current.content_stamp===stamp)){
      current.unread=false;
      if(typeof renderList==='function')renderList()
    }
  }else if(wasUnread&&current&&current.status==='completed'){
    current.unread=true;
    if(typeof renderList==='function')renderList()
  }
}
