// Conversation cache: in memory and in IndexedDB, merged with partial /messages replies.

function computerCacheScope(compId){
  if(!compId||compId==='local')return '';
  return 'pc:'+compId+':';
}

function activeConversationCacheScope(){
  return typeof activeComputerScope==='function'?activeComputerScope():''
}

function isActiveConversation(task){
  return task.status==='running'||task.status==='launching'||task.team?.status==='running'
    ||task.status_pending||task.pending_outbox?.length||task.needs_approval||Number(task.pending_approvals)>0
    ||task.awaiting||task.needs_input||task.pinned
}

function isProtectedMessageCacheEntry(entry){
  return !!(entry.openedAt||entry.source==='user'||entry.source==='active')
}

// Order eviction candidates from ordinary, least recently used to protected, most recently used.
function compareMessageCacheEntries(a,b){
  return Number(isProtectedMessageCacheEntry(a))-Number(isProtectedMessageCacheEntry(b))
    ||(a.accessedAt||a.savedAt||0)-(b.accessedAt||b.savedAt||0)
}

function effectiveMessageCacheSource(previous,source){
  return previous==='user'?'user':source??previous
}

function mergeMessageCacheMeta(previous={},next={}){
  return {
    source:effectiveMessageCacheSource(previous.source,next.source),
    openedAt:Math.max(previous.openedAt||0,next.openedAt||0),
    accessedAt:Math.max(previous.accessedAt||0,next.accessedAt||0),
  }
}

const IDB_MAX_CACHED_MESSAGES=80;

// Conversations already opened render at once; later reads fetch only what changed.
function createMessageCache(store,limit){
  const memory=new Map();
  const reads=new Map();
  const recentOpens=new Map();
  let reservedPrefetchSlots=0;
  const freeSlots=()=>Math.max(0,limit-memory.size);
  const scopedKey=id=>activeConversationCacheScope()+id;
  const scopedKeyFor=(compId,id)=>computerCacheScope(compId)+id;
  const belongsToScope=(key,scope)=>scope?key.startsWith(scope):!key.startsWith('pc:');
  const blockedUnscoped=scope=>!scope&&typeof Tatai!=='undefined'&&Tatai.net?.isRelay&&Tatai.computers;
  function oldestEntry(){
    let oldest=null;
    for(const item of memory){
      if(!oldest||compareMessageCacheEntries(item[1],oldest[1])<0)oldest=item;
    }
    return oldest
  }
  function canAdmitPrefetch(scope){
    if(scope===undefined||freeSlots()>0)return true;
    // Background polls may only use vacant slots for new ordinary entries.
    if(scope===null)return false;
    const oldest=oldestEntry();
    if(!oldest||isProtectedMessageCacheEntry(oldest[1]))return false;
    // Foreground prefetch can replace its own ordinary entry when it is next in line for eviction.
    return belongsToScope(oldest[0],scope)
  }
  function remember(key,entry,prefetchScope){
    if(!memory.has(key)&&!isProtectedMessageCacheEntry(entry)&&!canAdmitPrefetch(prefetchScope))return false;
    memory.delete(key);
    memory.set(key,entry);
    if(memory.size>limit)memory.delete(oldestEntry()[0]);
    return true
  }
  function persistTouch(key,meta){
    try{store?.touch?.(key,meta)?.catch?.(()=>{})}catch(e){}
  }
  function recordRecentOpen(key,openedAt){
    recentOpens.delete(key);
    recentOpens.set(key,openedAt);
    if(recentOpens.size>limit)recentOpens.delete(recentOpens.keys().next().value)
  }
  function updateSource(key,entry,requestedSource,persist=true){
    const source=effectiveMessageCacheSource(entry.source,requestedSource);
    if(source===entry.source)return entry;
    const updated={...entry,source};
    if(memory.has(key))memory.set(key,updated);
    if(persist)persistTouch(key,{source});
    return updated
  }
  async function loadByKey(key,{source,prefetchScope}={}){
    if(memory.has(key))return updateSource(key,memory.get(key),source);
    if(reads.has(key)){
      const read=reads.get(key);
      if(source)read.source=source;
      if(prefetchScope===undefined||read.prefetchScope===null)read.prefetchScope=prefetchScope;
      return read
    }
    const read=Promise.resolve().then(()=>store?.get(key)).then(entry=>{
      if(reads.get(key)!==read||!Array.isArray(entry?.messages))return memory.get(key)||null;
      const openedAt=recentOpens.get(key)||0;
      const meta=mergeMessageCacheMeta(entry,{openedAt,accessedAt:openedAt});
      const windowStart=Number.isInteger(entry.windowStart)?entry.windowStart:0;
      const loaded=updateSource(key,{...entry,windowStart,total:entry.total??windowStart+entry.messages.length,...mergeMessageCacheMeta(meta,read.touch)},read.source);
      remember(key,loaded,read.prefetchScope);
      return loaded
    },()=>memory.get(key)||null).finally(()=>{
      if(reads.get(key)===read)reads.delete(key)
    });
    read.source=source;
    read.prefetchScope=prefetchScope;
    reads.set(key,read);
    return read
  }
  function saveByKey(key,messages,revision,stamp,{source,prefetchScope,windowStart=0,total=windowStart+messages.length}={}){
    const savedAt=Date.now(),previous=memory.get(key);
    const openedAt=source==='user'?savedAt:(recentOpens.get(key)||previous?.openedAt||0);
    const accessedAt=source==='user'||source==='active'?savedAt:openedAt;
    const meta=mergeMessageCacheMeta(previous,{source,openedAt,accessedAt});
    if(source==='user')recordRecentOpen(key,meta.openedAt);
    const entry={messages,revision,stamp,savedAt,windowStart,total,...meta};
    if(!remember(key,entry,prefetchScope))return;
    reads.delete(key);
    const trimmed=Math.max(0,messages.length-IDB_MAX_CACHED_MESSAGES);
    const persisted={...entry,messages:trimmed?messages.slice(trimmed):messages,windowStart:windowStart+trimmed};
    try{store?.put(key,persisted,limit)?.catch?.(()=>{})}catch(e){}
  }
  return{
    peek(id){return memory.get(scopedKey(id))||null},
    peekFor(compId,id){return memory.get(scopedKeyFor(compId,id))||null},
    load(id,opts){return loadByKey(scopedKey(id),opts)},
    loadFor(compId,id,opts){return loadByKey(scopedKeyFor(compId,id),opts)},
    setSource(id,source){
      const key=scopedKey(id),entry=memory.get(key);
      if(entry)return updateSource(key,entry,source)
    },
    async syncSources(sessionList,scope=activeConversationCacheScope()){
      if(!Array.isArray(sessionList))return;
      const updates=new Map(),batch=typeof store?.syncSources==='function';
      for(const task of sessionList){
        if(!task?.session_id)continue;
        const key=scope+task.session_id,entry=memory.get(key),read=reads.get(key);
        const source=isActiveConversation(task)?'active':'prefetch';
        updates.set(key,source);
        if(entry)updateSource(key,entry,source,!batch);
        if(read)read.source=source;
      }
      if(batch&&updates.size){
        try{await store.syncSources(updates)}catch(e){}
      }
    },
    openedAt(id,scope=activeConversationCacheScope()){
      const key=scope+id;
      return recentOpens.get(key)||memory.get(key)?.openedAt||0
    },
    prefetchSlots(scope){
      let available=limit;
      for(const [key,entry] of memory){
        if(isProtectedMessageCacheEntry(entry)||(scope!==undefined&&!belongsToScope(key,scope)))available--;
      }
      return available
    },
    freeSlots,
    reservePrefetchSlot(scope){
      if(!freeSlots())return canAdmitPrefetch(scope)?()=>{}:null;
      if(freeSlots()<=reservedPrefetchSlots)return null;
      reservedPrefetchSlots++;
      return ()=>{reservedPrefetchSlots--};
    },
    touch(id,{opened=false}={}){
      const scope=activeConversationCacheScope();
      if(blockedUnscoped(scope))return;
      const key=scope+id,accessedAt=Date.now();
      const meta={accessedAt};
      if(opened){
        meta.openedAt=accessedAt;
        recordRecentOpen(key,accessedAt)
      }
      const entry=memory.get(key),read=reads.get(key);
      if(entry)remember(key,{...entry,...mergeMessageCacheMeta(entry,meta)});
      if(read)read.touch=mergeMessageCacheMeta(read.touch,meta);
      persistTouch(key,meta);
    },
    save(id,messages,revision,stamp=null,opts){
      const scope=activeConversationCacheScope();
      if(!blockedUnscoped(scope))saveByKey(scope+id,messages,revision,stamp,opts)
    },
    saveFor(compId,id,messages,revision,stamp=null,opts){saveByKey(scopedKeyFor(compId,id),messages,revision,stamp,opts)},
  }
}

// Splice a /messages reply into what the browser holds; null when the reply starts past it or prefix drifted.
function prefixSig(list){
  let total=0;
  const tags=[];
  for(const m of list){
    const text=typeof m?.text==='string'?m.text:'';
    total+=text.length;
    tags.push(String(m?.role||'').slice(0,1)+String(m?.reply_source||'').slice(0,1)+String(m?.phase||'').slice(0,1))
  }
  return list.length+':'+total+':'+tags.join(',')
}

const prefixCrc32Table=Uint32Array.from({length:256},(_,byte)=>{
  let crc=byte;
  for(let bit=0;bit<8;bit++)crc=(crc>>>1)^((crc&1)?0xedb88320:0);
  return crc
});

function prefixSigV2(list){
  const record=value=>value&&typeof value==='object'&&!Array.isArray(value)?value:null;
  const str=value=>String(value||'');
  const bool=(value,absent='0')=>value===true?'1':value===false?'0':absent;
  const count=value=>Array.isArray(value)?String(value.length):'0';
  let total=0;
  const rows=list.map(message=>{
    const m=record(message)||{};
    const text=typeof m.text==='string'?m.text:'';
    const pc=record(m.post_deploy_commit),trigger=record(m.trigger),team=record(m.team_meta)||{};
    total+=text.length;
    let row=[
      str(m.role),str(m.reply_source),str(m.phase),str(m.kind),str(m.request_id),
      count(m.images),count(m.tool_steps),bool(m.asks_question),bool(m.worktree_conflict_child),
      str(m.worktree_conflict_state),bool(m.worktree_conflict_manual),
      m.worktree_conflict_attempt==null?'':String(m.worktree_conflict_attempt),
      bool(m.worktree_deploy_child),str(m.event_state),str(m.event_kind),bool(m.dismissed),
      pc?str(pc.status)+'/'+str(pc.commit):'',str(trigger?.kind),
      str(team.kind),str(team.role_id),bool(team.is_intermediate,''),str(team.status),
      bool(team.resolved,''),str(team.gate_verdict),str(team.checkpoint_kind),str(team.alert_id),
      str(team.alert_state||team.resolution),text,
    ].join('\x1f');
    if(Array.isArray(m.inline_images)&&m.inline_images.length){
      const inlinePart=m.inline_images.filter(ref=>record(ref)).map(ref=>str(ref.source)+'\x1d'+str(ref.url)).join(',');
      if(inlinePart)row+='\x1f'+'ii:'+inlinePart
    }
    return row
  });
  const bytes=new TextEncoder().encode(rows.join('\x1e'));
  let forward=0xffffffff,reverse=0xffffffff;
  for(let i=0,end=bytes.length-1;i<bytes.length;i++){
    forward=(forward>>>8)^prefixCrc32Table[(forward^bytes[i])&255];
    reverse=(reverse>>>8)^prefixCrc32Table[(reverse^bytes[end-i])&255];
  }
  const hex=crc=>((crc^0xffffffff)>>>0).toString(16).padStart(8,'0');
  return 'v2:'+list.length+':'+total+':'+hex(forward)+':'+hex(reverse)
}

function mergeMessages(old,data,windowStart=0){
  if(data.broker_tail_splice===true){
    if(!Number.isInteger(data.start)||data.window_start!==windowStart||!Array.isArray(data.messages)||!data.messages.length)return null;
    const localStart=data.start-windowStart;
    if(localStart<0||localStart>=old.length)return null;
    const overlapCount=old.length-localStart;
    // Exclude the mutable streaming tail when there is a stable preceding anchor.
    const anchorCount=overlapCount>=2?Math.min(3,overlapCount-1,data.messages.length):1;
    if(prefixSigV2(old.slice(localStart,localStart+anchorCount))!==prefixSigV2(data.messages.slice(0,anchorCount)))return null;
    return old.slice(0,localStart).concat(data.messages)
  }
  if(data.window_reset===true)return data.messages||[];
  if(!Number.isInteger(data.start))return data.messages||[];
  if(data.start<0)return null;
  // Pre-window servers can still send a complete transcript.
  if(windowStart>0&&data.start===0&&data.window_start===undefined)return data.messages||[];
  if(!old.length&&data.start>0&&!data.unchanged&&(arguments.length>=3||data.window_start!==undefined))return data.messages||[];
  if(data.window_start!==undefined&&data.window_start!==windowStart)return null;
  const localStart=data.start-windowStart;
  if(localStart<0||localStart>old.length)return null;
  if(arguments.length===2&&data.unchanged===true&&data.prefix_sig_v2===undefined&&data.start===old.length)return old;
  const prefix=old.slice(0,localStart);
  if(data.window_sig!==undefined){
    if(prefixSigV2(prefix)!==data.window_sig)return null;
  }else if(data.prefix_sig_v2!==undefined){
    if(prefixSigV2(prefix)!==data.prefix_sig_v2)return null;
  }else if(data.prefix_sig!==undefined&&prefixSig(prefix)!==data.prefix_sig)return null;
  if(data.unchanged===true)return localStart===old.length?old:null;
  return prefix.concat(data.messages||[])
}

function mergeOlderMessagePage(currentMessages,currentWindowStart,pageData){
  if(!Array.isArray(pageData.messages))return null;
  if(pageData.page!==true){
    if(pageData.window_reset===true||pageData.start>0||pageData.unchanged)return null;
    const anchor=pageData.messages.slice(currentWindowStart,currentWindowStart+Math.min(3,currentMessages.length));
    if(prefixSigV2(anchor)!==prefixSigV2(currentMessages.slice(0,3)))return null;
    return {messages:pageData.messages,windowStart:0,total:pageData.total??pageData.messages.length,hasMore:false}
  }
  if(pageData.end!==currentWindowStart||!Number.isInteger(pageData.start)||pageData.start<0
    ||pageData.start>=pageData.end||pageData.messages.length!==pageData.end-pageData.start)return null;
  if(pageData.next_anchor_sig!==prefixSigV2(currentMessages.slice(0,Math.min(3,currentMessages.length))))return null;
  return {messages:pageData.messages.concat(currentMessages),windowStart:pageData.start,
    total:pageData.total??currentWindowStart+currentMessages.length,hasMore:pageData.has_more??pageData.start>0}
}

function idbConversationStore(){
  if(typeof indexedDB==='undefined')return null;
  let opening=null;
  const db=()=>opening||(opening=new Promise((resolve,reject)=>{
    const request=indexedDB.open('session-board-conversations',6);
    request.onupgradeneeded=()=>{
      const res=request.result;
      const hadConv=res.objectStoreNames.contains('conversations');
      const conv=hadConv?request.transaction.objectStore('conversations'):res.createObjectStore('conversations');
      if(!res.objectStoreNames.contains('meta')){
        const meta=res.createObjectStore('meta');
        if(hadConv&&typeof conv.openKeyCursor==='function'){
          const kc=conv.openKeyCursor();
          kc.onsuccess=()=>{
            const c=kc.result;
            if(!c)return;
            meta.put({savedAt:1},c.key);
            c.continue()
          }
        }
      }
    };
    request.onsuccess=()=>resolve(request.result);
    request.onerror=()=>reject(request.error)
  }));
  const run=(stores,mode,work)=>db().then(handle=>new Promise((resolve,reject)=>{
    const tx=handle.transaction(stores,mode);
    let result;
    Promise.resolve(work(tx,value=>result=value)).catch(reject);
    tx.oncomplete=()=>resolve(result);
    tx.onerror=tx.onabort=()=>reject(tx.error)
  }));
  return{
    get:id=>run(['conversations','meta'],'readonly',(tx,done)=>{
      const entry=tx.objectStore('conversations').get(id);
      const meta=tx.objectStore('meta').get(id);
      meta.onsuccess=()=>done(entry.result?{...entry.result,...mergeMessageCacheMeta(entry.result,meta.result)}:null)
    }),
    touch:(id,changes)=>run('meta','readwrite',tx=>{
      const meta=tx.objectStore('meta'),current=meta.get(id);
      current.onsuccess=()=>{
        if(current.result)meta.put({...current.result,...mergeMessageCacheMeta(current.result,changes)},id);
      }
    }),
    syncSources:updates=>run('meta','readwrite',tx=>{
      const meta=tx.objectStore('meta'),scan=meta.openCursor();
      scan.onsuccess=()=>{
        const cursor=scan.result;
        if(!cursor)return;
        const current=cursor.value;
        const source=effectiveMessageCacheSource(current.source,updates.get(cursor.key));
        if(source!==current.source)meta.put({...current,source},cursor.key);
        cursor.continue();
      }
    }),
    put:(id,entry,limit)=>run(['conversations','meta'],'readwrite',tx=>{
      const conv=tx.objectStore('conversations'),meta=tx.objectStore('meta');
      const savedAt=Number(entry?.savedAt)||Date.now();
      const current=meta.get(id);
      current.onsuccess=()=>{
        conv.put(entry,id);
        meta.put({savedAt,...mergeMessageCacheMeta(current.result,entry)},id);
        const all=meta.openCursor(),seen=[];
        all.onsuccess=()=>{
          const cursor=all.result;
          if(cursor){
            seen.push([cursor.key,cursor.value]);
            cursor.continue();
            return
          }
          if(seen.length<=limit)return;
          seen.sort((a,b)=>compareMessageCacheEntries(a[1],b[1])||Number(a[0]===id)-Number(b[0]===id));
          for(const [key] of seen.slice(0,seen.length-limit)){
            meta.delete(key);
            conv.delete(key)
          }
        }
      }
    })
  }
}

const LEGACY_BOARD_SNAPSHOT_PREFIX='tatai.board.tasksCache.v1:';
const BOARD_SNAPSHOT_PREFIX='tatai.board.tasksCache.v2:';
const BOARD_SNAPSHOT_MAX_TASKS=120;

function slimIntegratorBatchForCache(batch){
  if(!batch||typeof batch!=='object'||Array.isArray(batch))return null;
  const clip=(value,limit)=>typeof value==='string'?value.slice(0,limit):'';
  const out={dismissed:!!batch.dismissed};
  for(const key of ['batch_id','kind','state','target_branch','target_commit']){
    if(typeof batch[key]==='string')out[key]=batch[key];
  }
  for(const key of ['batch_seq','started_at','completed_at','queued_at']){
    if(typeof batch[key]==='string'||typeof batch[key]==='number'&&Number.isFinite(batch[key]))out[key]=batch[key];
  }
  const size=typeof batch.batch_size==='number'&&Number.isFinite(batch.batch_size)
    ?batch.batch_size:(batch.job_ids||batch.source_sessions)?.length;
  if(Number.isFinite(size))out.batch_size=Math.max(0,Math.floor(size));
  if(batch.deferred_install?.status)out.deferred_install={status:clip(batch.deferred_install.status,32)};
  return out
}

function slimIntegratorForCache(info){
  const out={slim:true};
  if(!info||typeof info!=='object'||Array.isArray(info))return out;
  const clip=(value,limit)=>typeof value==='string'?value.slice(0,limit):'';
  for(const key of ['repo_root','host','title','status','active_batch_id','active_run_session_id',
    'last_deployed_commit','target_branch','pending_kind']){
    if(typeof info[key]==='string')out[key]=info[key];
  }
  out.pending=!!info.pending;
  for(const key of ['pending_merge_count','pending_deploy_count']){
    const count=Number(info[key]);
    out[key]=Number.isFinite(count)?Math.max(0,Math.floor(count)):0;
  }
  for(const key of ['active_batch','latest_batch','blocked_batch']){
    const batch=slimIntegratorBatchForCache(info[key]);
    if(batch)out[key]=batch;
  }
  if(info.queue_blocker&&typeof info.queue_blocker==='object'&&!Array.isArray(info.queue_blocker)){
    out.queue_blocker={reason:clip(info.queue_blocker.reason,64),message:clip(info.queue_blocker.message,200)};
  }
  return out
}

function slimTaskForCache(t){
  if(!t||typeof t!=='object'||!t.session_id)return null;
  // The list badge can be cached, while pending questions require fresh data.
  const out={
    session_id:t.session_id,
    provider:t.provider||'codex',
    project_name:t.project_name||'',
    title:t.title||'',
    cwd:t.cwd||'',
    status:t.status||'completed',
    unread:!!t.unread,
    unread_viewed:!!t.unread_viewed,
    board_archived:!!t.board_archived,
    last_activity_at:t.last_activity_at||0,
    updated_at:t.updated_at||0,
    content_stamp:t.content_stamp||'',
  };
  for(const key of ['project_root','repo_root']){
    if(typeof t[key]==='string'&&t[key])out[key]=t[key];
  }
  if(t.worktree_deploy_running)out.worktree_deploy_running=true;
  if(t.is_repo_integrator===true){
    out.is_repo_integrator=true;
    out.integrator=slimIntegratorForCache(t.integrator);
  }
  if(t.custom_title)out.custom_title=t.custom_title;
  if(t.status_pending)out.status_pending=t.status_pending;
  if(t.needs_approval)out.needs_approval=true;
  if(t.pending_approvals)out.pending_approvals=t.pending_approvals;
  if(t.awaiting)out.awaiting=t.awaiting;
  if(t.needs_input)out.needs_input=true;
  if(t.prompt_at)out.prompt_at=t.prompt_at;
  if(t.turn_started_at)out.turn_started_at=t.turn_started_at;
  if(t.created_at)out.created_at=t.created_at;
  if(t.last_turn_tokens)out.last_turn_tokens=t.last_turn_tokens;
  if(t.last_turn_duration_ms)out.last_turn_duration_ms=t.last_turn_duration_ms;
  if(t.pinned){out.pinned=true;out.pinned_at=t.pinned_at||0}
  if(t.model)out.model=t.model;
  if(t.effort)out.effort=t.effort;
  if(t.effective_transport)out.effective_transport=t.effective_transport;
  if(typeof t.supports_mid_turn_followup==='boolean')out.supports_mid_turn_followup=t.supports_mid_turn_followup;
  if(t.last_error)out.last_error=t.last_error;
  if(t.origin)out.origin=t.origin;
  if(t.endpoint)out.endpoint=t.endpoint;
  if(t.permission_tier)out.permission_tier=t.permission_tier;
  if(t.has_team_resume_config||t.team_resume_config)out.has_team_resume_config=true;
  const goals=t.goal_ledger||t.team?.goal_ledger;
  if(goals&&(goals.epoch>1||goals.slim||goals.items?.length||goals.pending_messages?.length||goals.counts?.pending_raw
      ||['running','failed'].includes(goals.distill_status))){
    const clip=(value,limit)=>typeof value==='string'?value.slice(0,limit):'';
    const {epoch,ledger_version,distilled_seq,last_raw_seq,distill_status,counts}=goals;
    out.goal_ledger={epoch,ledger_version,distilled_seq,last_raw_seq,distill_status,counts,slim:true};
    if(typeof goals.distill_error==='string')out.goal_ledger.distill_error=clip(goals.distill_error,180);
    if(Array.isArray(goals.items))out.goal_ledger.items=goals.items.slice(0,60).map(item=>({
      item_key:item.item_key,kind:item.kind,status:item.status,source:item.source,
      text:clip(item.text,500),requires_human:!!item.requires_human,
      evidence:clip(item.evidence,800),verified_tree_sha:clip(item.verified_tree_sha,7),
    }));
    if(Array.isArray(goals.pending_messages))out.goal_ledger.pending_messages=goals.pending_messages.slice(0,20).map(msg=>({
      seq:msg.seq,text:clip(msg.text,500),source:msg.source,created_at:msg.created_at,
    }));
  }
  if(t.team?.enabled){
    const team=t.team;
    out.team={
      enabled:true,
      slim:true,
      role_count:team.roles?.length||team.role_count||0,
      name:team.name||'',
      mode:team.mode||'',
      status:team.status||'',
      active_role_id:team.active_role_id||'',
      active_role_name:team.active_role_name||'',
      active_role_host:team.active_role_host||'',
      phase_label:team.phase_label||'',
      roles:Array.isArray(team.roles)?team.roles.map(r=>{
        const slimRole={
          id:r?.id||'',
          mention:r?.mention||r?.id||'',
          name:r?.name||'',
          host:r?.host||'',
          color:r?.color||'',
          model:r?.model||'',
          enabled:r?.enabled!==false,
          can_delegate:!!r?.can_delegate,
        };
        if(r?.session_policy==='reuse'||r?.session_policy==='fresh')slimRole.session_policy=r.session_policy;
        return slimRole;
      }):[],
    };
    if(Array.isArray(team.active_roles)&&team.active_roles.length){
      out.team.active_roles=team.active_roles.slice(0,12).map(slot=>{
        const slimSlot={
          role_id:slot?.role_id||'',
          role_name:slot?.role_name||'',
          mention:slot?.mention||slot?.role_id||'',
          color:slot?.color||'',
          host:slot?.host||'',
          harness:slot?.harness||'',
          brief:typeof slot?.brief==='string'?slot.brief.slice(0,96):'',
        };
        const slotId=typeof slot?.slot_id==='string'?slot.slot_id.trim():'';
        if(slotId)slimSlot.slot_id=slotId.slice(0,64);
        const instIdx=Number(slot?.instance_index);
        if(Number.isFinite(instIdx)&&instIdx>0)slimSlot.instance_index=Math.round(instIdx);
        const sliceLabel=typeof slot?.slice_label==='string'?slot.slice_label.trim():'';
        if(sliceLabel)slimSlot.slice_label=sliceLabel.slice(0,48);
        if(Array.isArray(slot?.scope_paths)&&slot.scope_paths.length){
          const scopes=slot.scope_paths.slice(0,24).map(p=>(typeof p==='string'?p.trim().slice(0,160):'')).filter(Boolean).slice(0,12);
          if(scopes.length)slimSlot.scope_paths=scopes;
        }
        if(slot?.worker_sid)slimSlot.worker_sid=String(slot.worker_sid).slice(0,80);
        return slimSlot;
      });
    }
    if(team.revision_count>0)out.team.revision_count=team.revision_count;
    if(Array.isArray(team.hosts))out.team.hosts=team.hosts.slice(0,8);
    const gate=team.final_gate_state;
    if(gate&&typeof gate==='object'&&!Array.isArray(gate)){
      const {status,round,max_rejections,model,effort,host,accepted_at,stagnation_stop_loss}=gate;
      const slimGate={status,round,max_rejections,model,effort,host};
      if(accepted_at!=null)slimGate.accepted_at=accepted_at;
      if(typeof stagnation_stop_loss==='boolean')slimGate.stagnation_stop_loss=stagnation_stop_loss;
      if(status==='fuse_warning'){
        if(typeof gate.summary==='string')slimGate.summary=gate.summary.slice(0,800);
        if(Array.isArray(gate.hard_issues)){
          slimGate.hard_issue_count=gate.hard_issues.length;
          slimGate.hard_issues=gate.hard_issues.slice(0,6).map(issue=>({
            item_text:typeof issue?.item_text==='string'?issue.item_text.slice(0,300):'',
            reason:typeof issue==='string'?issue.slice(0,500):typeof issue?.reason==='string'?issue.reason.slice(0,500):'',
            category:typeof issue?.category==='string'?issue.category.slice(0,64):'',
            action_required:typeof issue?.action_required==='string'?issue.action_required.slice(0,64):'',
          }));
        }
      }
      out.team.final_gate_state=slimGate;
    }
    if(!goals&&Array.isArray(team.acceptance_items)){
      out.team.acceptance_items=team.acceptance_items.slice(0,60).map(item=>{
        const slimItem={
          item_key:item?.item_key||'',
          text:typeof item?.text==='string'?item.text.slice(0,500):'',
          status:item?.status||'',
          source:item?.source||'',
          evidence:typeof item?.evidence==='string'?item.evidence.slice(0,800):'',
        };
        if(item?.requires_human)slimItem.requires_human=true;
        return slimItem;
      });
    }
  }
  return out
}

function createBoardSnapshotCache(storage){
  const keyFor=scope=>BOARD_SNAPSHOT_PREFIX+(scope||'local');
  const blockedUnscoped=scope=>!scope&&typeof Tatai!=='undefined'&&Tatai.net?.isRelay
    &&Tatai.computers&&Tatai.computers.mode!=='local';
  function clearLegacy(scope){
    try{storage?.removeItem(LEGACY_BOARD_SNAPSHOT_PREFIX+(scope||'local'))}catch(e){}
  }
  function load(scope){
    if(!storage||blockedUnscoped(scope))return null;
    clearLegacy(scope);
    try{
      const raw=storage.getItem(keyFor(scope));
      if(!raw)return null;
      const parsed=JSON.parse(raw);
      if(!parsed||!Array.isArray(parsed.tasks))return null;
      const tasks=parsed.tasks.filter(x=>x&&x.session_id);
      for(const task of tasks){
        delete task.pending_questions;
        delete task.questions_connected
        // Snapshots saved before the slim marker also omitted role prompts.
        if(task.team?.enabled)task.team.slim=true;
      }
      return {
        tasks,
        selected:typeof parsed.selected==='string'?parsed.selected:null,
        installedHosts:parsed.installedHosts&&typeof parsed.installedHosts==='object'?parsed.installedHosts:null,
        savedAt:Number(parsed.savedAt)||0,
      }
    }catch(e){return null}
  }
  function save(scope,{tasks:listItems,selected:selId=null,installedHosts=null}={}){
    if(!storage||blockedUnscoped(scope)||!Array.isArray(listItems))return;
    try{
      const slim=[];
      let ordinaryCount=0;
      for(const item of listItems){
        if(item?.is_repo_integrator!==true&&ordinaryCount>=BOARD_SNAPSHOT_MAX_TASKS)continue;
        const s=slimTaskForCache(item);
        if(s){
          slim.push(s);
          if(item.is_repo_integrator!==true)ordinaryCount++;
        }
      }
      const prev=load(scope);
      const nextSelected=selId||(prev?.selected&&slim.some(t=>t.session_id===prev.selected)?prev.selected:null);
      const nextHosts=installedHosts&&typeof installedHosts==='object'?installedHosts:(prev?.installedHosts||null);
      storage.setItem(keyFor(scope),JSON.stringify({
        tasks:slim,
        selected:nextSelected,
        installedHosts:nextHosts,
        savedAt:Date.now(),
      }));
      clearLegacy(scope);
    }catch(e){}
  }
  function touchSelected(scope,selId){
    if(!storage||!selId||blockedUnscoped(scope))return;
    try{
      const prev=load(scope);
      if(!prev||prev.selected===selId)return;
      storage.setItem(keyFor(scope),JSON.stringify({...prev,selected:selId}))
    }catch(e){}
  }
  return {load,save,touchSelected}
}
