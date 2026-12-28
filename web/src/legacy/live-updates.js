// Pushed change events and the fallback poll.

let readSyncChannel=null;
let streamErrorTimer=null;
let hiddenSummaryTimer=null,hiddenSummaryAbort=null,lastHiddenSummaryAt=-Infinity,hiddenSummaryDirty=false;
const LIVE_POLL_MS=60000,FALLBACK_POLL_MS=3000,STREAM_ERROR_GRACE_MS=5000,HIDDEN_SUMMARY_INTERVAL_MS=5000;

function boardUpdatesHidden(){
  return globalThis.document?.visibilityState==='hidden'
}

function ensureReadSyncChannel(){
  if(readSyncChannel||typeof BroadcastChannel!=='function')return readSyncChannel;
  try{
    const ch=new BroadcastChannel('tatai.read-sync');
    if(typeof ch.unref==='function')ch.unref();
    ch.onmessage=e=>{
      const msg=e?.data;
      if(!msg||msg.type!=='session-read'||typeof msg.sessionId!=='string')return;
      const task=Array.isArray(tasks)?tasks.find(x=>x.session_id===msg.sessionId):null;
      if(task&&task.unread&&(!msg.stamp||!task.content_stamp||task.content_stamp===msg.stamp)){
        task.unread=false;
        if(typeof renderList==='function')renderList()
      }
      kick()
    };
    readSyncChannel=ch
  }catch(e){readSyncChannel=null}
  return readSyncChannel
}

function broadcastSessionRead(sessionId,stamp){
  if(!sessionId)return;
  try{
    ensureReadSyncChannel()?.postMessage({type:'session-read',sessionId,stamp:stamp||null})
  }catch(e){}
}

// Changes are pushed while the stream is up (then a slow safety poll); without it, poll quickly as before.
function schedulePoll(){
  clearTimeout(pollTimer);
  pollTimer=null;
  if(boardUpdatesHidden())return;
  const myEpoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const timer=pollTimer=setTimeout(async()=>{
    if(typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch))return;
    if(!boardUpdatesHidden()&&!resumeQueued)await refresh();
    if(pollTimer===timer)schedulePoll()
  },liveEvents?LIVE_POLL_MS:FALLBACK_POLL_MS)
}

function pauseLiveUpdates(){
  clearTimeout(pollTimer);
  clearTimeout(kickTimer);
  pollTimer=kickTimer=null
}

function cancelHiddenSummary(){
  clearTimeout(hiddenSummaryTimer);
  hiddenSummaryTimer=null;
  hiddenSummaryDirty=false;
  hiddenSummaryAbort?.abort();
  hiddenSummaryAbort=null
}

function queueHiddenSummary(){
  hiddenSummaryDirty=true;
  if(Tatai.shareGuest?.active||(typeof isShareGuest==='function'&&isShareGuest()))return;
  if(hiddenSummaryTimer!==null||hiddenSummaryAbort)return;
  const delay=HIDDEN_SUMMARY_INTERVAL_MS-(Date.now()-lastHiddenSummaryAt);
  if(delay<=0)void syncHiddenSummary();
  else hiddenSummaryTimer=setTimeout(()=>{
    hiddenSummaryTimer=null;
    void syncHiddenSummary()
  },delay)
}

async function syncHiddenSummary(){
  if(!boardUpdatesHidden()||!hiddenSummaryDirty)return;
  const myEpoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const controller=hiddenSummaryAbort=new AbortController();
  lastHiddenSummaryAt=Date.now();
  hiddenSummaryDirty=false;
  try{
    const data=await fetchBoardJson('/api/summary',{signal:controller.signal,priority:'high'});
    if(controller.signal.aborted||!boardUpdatesHidden()||
      (typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch)))return;
    const metrics=summarizeComputerCounts(data);
    Tatai.computers?.reportActiveMetrics?.(metrics);
    const peers=Tatai.computers?.list?.();
    if(peers?.length)Tatai.tabBadge?.syncFromComputers?.(peers,Tatai.computers.activeId?.());
    else Tatai.tabBadge?.setCount?.(metrics.attention)
  }catch(e){
    // The next change or foreground refresh will retry.
  }finally{
    if(hiddenSummaryAbort===controller){
      hiddenSummaryAbort=null;
      if(hiddenSummaryDirty&&boardUpdatesHidden())queueHiddenSummary()
    }
  }
}

const REMOTE_BACKGROUND_REFRESH_MS=1200;
// Keep list/approval events flowing; only a matching completed conversation read is quiet.
function remoteMessageReadIsRecent(read,id,stamp,epoch,generation){
  return !!(read&&stamp&&read.id===id&&read.stamp===stamp&&read.epoch===epoch
    &&read.generation===generation&&Date.now()-read.at>=0&&Date.now()-read.at<1500)
}
let kickFast=false;

function remoteBackgroundDelay(epoch){
  return typeof lastListRefreshEpoch!=='undefined'&&lastListRefreshEpoch===epoch
    ?Math.max(0,lastListRefreshAt+REMOTE_BACKGROUND_REFRESH_MS-Date.now()):0
}

function scheduleBoardKick(backgroundOnly,{debounce=true}={}){
  if(boardUpdatesHidden())return;
  const remote=!!(Tatai.net?.isRelay||Tatai.computers?.isActiveRemote?.());
  if(backgroundOnly&&kickTimer!==null)return;
  clearTimeout(kickTimer);
  kickFast=!backgroundOnly;
  const epoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const remaining=backgroundOnly&&remote?remoteBackgroundDelay(epoch):0;
  const delay=remaining||(!debounce?0:remote?350:120);
  kickTimer=setTimeout(()=>{
    kickTimer=null;
    const fast=kickFast;
    kickFast=false;
    if(!boardUpdatesHidden()&&(typeof isCurrentComputerEpoch!=='function'||isCurrentComputerEpoch(epoch))){
      refresh({backgroundOnly:!fast})
    }
  },delay)
}

function kick({changedSids=null}={}){
  if(resumeQueued){resumePendingKick=true;return}
  if(boardUpdatesHidden())return;
  const remote=!!(Tatai.net?.isRelay||Tatai.computers?.isActiveRemote?.());
  const backgroundOnly=remote&&Array.isArray(changedSids)&&typeof selected!=='undefined'&&!!selected
    &&!changedSids.includes(selected);
  if(!backgroundOnly){
    Tatai.approvals?.markEventDirty?.();
    if(Tatai.settings?.isOpen?.())Tatai.settings.refreshActive?.()
  }
  scheduleBoardKick(backgroundOnly)
}

let lastEventAt=0,resumeQueued=null,resumePendingKick=false;
let sharedEventsManager=null,unsubscribeSharedEvents=null;
const activeEventTokens=new Map();
const RELAY_RESUME_LIMIT_MS=3500;

function onActiveComputerEvent(evt){
  const activeId=sharedEventsManager?.activeId?.();
  const active=evt.id===activeId;
  if(evt.source==='status'){
    if(!active)return;
    liveEvents=Boolean(sharedEventsManager.isEventsLive?.(activeId));
    schedulePoll();
    return;
  }
  if(evt.source==='resume'){
    if(active&&!boardUpdatesHidden())kick();
    return;
  }
  if((evt.source!=='sse'&&evt.source!=='peer-sse')||evt.connected===false)return;
  const token=evt.source==='peer-sse'?`${evt.eventToken??''}|${evt.mirrorRev??''}`:evt.token;
  const previous=activeEventTokens.get(evt.id);
  if(token!==undefined)activeEventTokens.set(evt.id,token);
  if(!active)return;
  lastEventAt=Date.now();
  const live=evt.mirrorLive!==false;
  if(liveEvents!==live){
    liveEvents=live;
    schedulePoll();
  }
  if(previous!==undefined ? previous===token : evt.initial)return;
  if(boardUpdatesHidden())queueHiddenSummary();
  else kick({changedSids:evt.source==='sse'?evt.changedSids??null:null});
}

function connectEvents({forceReconnect=false}={}){
  ensureReadSyncChannel();
  clearTimeout(streamErrorTimer);
  streamErrorTimer=null;
  cancelHiddenSummary();
  const computers=Tatai.computers;
  const guest=Tatai.shareGuest?.active||(typeof isShareGuest==='function'&&isShareGuest());
  if(!guest&&typeof computers?.subscribeEvents==='function'){
    eventSource?.close?.();
    eventSource=null;
    if(sharedEventsManager!==computers){
      unsubscribeSharedEvents?.();
      activeEventTokens.clear();
      sharedEventsManager=computers;
      unsubscribeSharedEvents=computers.subscribeEvents(onActiveComputerEvent);
    }
    if(forceReconnect)computers.ensureActiveEvents?.({reconnect:true});
    else computers.ensureActiveEvents?.();
    liveEvents=Boolean(computers.isEventsLive?.(computers.activeId?.()));
    schedulePoll();
    return;
  }
  unsubscribeSharedEvents?.();
  unsubscribeSharedEvents=sharedEventsManager=null;
  if(!Tatai.net.canStream())return;
  const myEpoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const stale=src=>src!==eventSource||(typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch));
  try{
    eventSource?.close();
    let last=null,pendingDelta=null,recovering=false;
    lastEventAt=Date.now();
    const source=eventSource=Tatai.net.events('/api/events');
    const markLive=()=>{
      clearTimeout(streamErrorTimer);
      streamErrorTimer=null;
      lastEventAt=Date.now();
      const wasLive=liveEvents;
      liveEvents=true;
      if(!wasLive)schedulePoll()
    };
    source.onopen=()=>{if(!stale(source))markLive()};
    source.addEventListener?.('ping',()=>{if(!stale(source))markLive()});
    if(!guest)source.addEventListener?.('delta',e=>{
      if(stale(source))return;
      pendingDelta=null;
      try{pendingDelta=JSON.parse(e.data)}catch(e){}
    });
    source.onmessage=e=>{
      if(stale(source))return;
      markLive();
      const changed=last!==null&&(e.data!==last||recovering);
      const dot=e.data.lastIndexOf('.');
      const suffix=e.data.slice(dot+1);
      const seq=dot>=0&&/^\d+$/.test(suffix)?Number(suffix):NaN;
      const changedSids=!recovering&&Number.isSafeInteger(seq)&&pendingDelta?.seq===seq
        &&Array.isArray(pendingDelta.sids)&&pendingDelta.sids.every(sid=>typeof sid==='string'&&sid)
        ?pendingDelta.sids:null;
      pendingDelta=null;
      recovering=false;
      last=e.data;
      if(changed){
        if(boardUpdatesHidden())queueHiddenSummary();
        else kick({changedSids})
      }
    };
    source.onerror=()=>{
      if(stale(source))return;
      pendingDelta=null;
      recovering=!guest&&last!==null;
      if(!liveEvents||streamErrorTimer!==null)return;
      streamErrorTimer=setTimeout(()=>{
        streamErrorTimer=null;
        if(stale(source))return;
        liveEvents=false;
        schedulePoll()
      },STREAM_ERROR_GRACE_MS)
    }
  }catch(e){
    liveEvents=false;
    schedulePoll()
  }
}

function resume({hiddenMs=0,forceProbe=false,reconnectEvents=false,relayReady=false}={}){
  if(boardUpdatesHidden()){
    if(relayReady&&(reconnectEvents||!eventSource||eventSource.readyState===2))connectEvents({forceReconnect:reconnectEvents});
    return
  }
  cancelHiddenSummary();
  schedulePoll();
  clearTimeout(kickTimer);
  kickTimer=null;
  const relay=Tatai.relay;
  const connection=relay?.connection;
  const myEpoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  if(hiddenMs<3000&&resumeQueued?.connection===connection&&resumeQueued?.epoch===myEpoch){
    resumeQueued.reconnectEvents||=reconnectEvents;
    resumeQueued.relayReady||=relayReady;
    return resumeQueued.promise
  }
  const job=resumeQueued={connection,epoch:myEpoch,reconnectEvents,relayReady,promise:null};
  job.promise=Promise.resolve().then(async()=>{
    if(relay?.resume&&!job.relayReady){
      let timer;
      let ready;
      try{
        ready=await Promise.race([
          relay.resume({hiddenMs,forceProbe,staleLink:(lastEventAt>0&&Date.now()-lastEventAt>8000)||Boolean(Tatai.computers?.activeEventsStale?.(8000))}),
          new Promise(resolve=>{timer=setTimeout(()=>resolve(false),RELAY_RESUME_LIMIT_MS)})
        ])
      }catch(e){ready=false}
      finally{clearTimeout(timer)}
      // A new encrypted session calls resume again when it is ready.
      if(!ready&&!job.relayReady&&!(relay.connection?.status?.state==='connected'&&!relay.connection.status.recovering))return
    }
    if(resumeQueued!==job||connection!==relay?.connection||(typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch)))return;
    if(boardUpdatesHidden())return;
    const staleEvents=Date.now()-lastEventAt>20000||Boolean(Tatai.computers?.activeEventsStale?.(20000));
    if(job.reconnectEvents||!eventSource||eventSource.readyState===2||staleEvents)connectEvents({forceReconnect:Boolean(job.reconnectEvents||staleEvents)});
    schedulePoll();
    Tatai.approvals?.markEventDirty?.();
    if(Tatai.settings?.isOpen?.())Tatai.settings.refreshActive?.();
    if(typeof flushPendingViewedSync==='function')flushPendingViewedSync();
    if(typeof syncSelectedViewedState==='function')syncSelectedViewedState();
    if(typeof refresh==='function')refresh();
    if(typeof selected!=='undefined'&&selected&&!(typeof draft!=='undefined'&&draft)){
      if(typeof refreshMessages==='function')refreshMessages();
      if(typeof refreshFollowup==='function')refreshFollowup()
    }
  }).finally(()=>{
    if(resumeQueued!==job)return;
    resumeQueued=null;
    if(resumePendingKick){
      resumePendingKick=false;
      if(connection===relay?.connection&&(typeof isCurrentComputerEpoch!=='function'||isCurrentComputerEpoch(myEpoch)))kick()
    }
  });
  return job.promise
}

if(typeof document!=='undefined'){
  document.addEventListener?.('visibilitychange',()=>{
    if(boardUpdatesHidden()){
      if(typeof Tatai==='undefined'||!Tatai.relay?.resume)pauseLiveUpdates()
    }else{
      if(typeof flushPendingViewedSync==='function')flushPendingViewedSync();
      if(typeof syncSelectedViewedState==='function')syncSelectedViewedState()
    }
  })
}

let runningStaleTickTimer=null;

function tickStalledRunningUI(){
  if(typeof tasks==='undefined'||!Array.isArray(tasks)||!tasks.some(t=>t&&t.status==='running'))return false;
  if(typeof renderList==='function')renderList();
  if(typeof selected!=='undefined'&&selected){
    if(typeof showTask==='function')showTask();
    const current=tasks.find(t=>t&&t.session_id===selected);
    if(current&&current.status==='running'&&typeof renderConversation==='function'&&typeof serverMessages!=='undefined'&&Array.isArray(serverMessages)&&serverMessages.length){
      renderConversation()
    }
  }
  return true
}

function startRunningStaleTicker(){
  if(runningStaleTickTimer||typeof setInterval!=='function')return runningStaleTickTimer;
  runningStaleTickTimer=setInterval(tickStalledRunningUI,30000);
  runningStaleTickTimer?.unref?.();
  return runningStaleTickTimer
}

let liveTurnTickTimer=null;

function tickLiveTurnMetrics(){
  if(typeof document!=='undefined'&&document.visibilityState==='hidden')return false;
  if(typeof selected==='undefined'||!selected||(typeof draft!=='undefined'&&draft)){
    stopLiveTurnTimer();
    return false
  }
  const current=Array.isArray(tasks)?tasks.find(t=>t&&t.session_id===selected):null;
  const running=!!(current&&(current.team?(current.team.status==='running'):(current.status==='running'||(typeof followup!=='undefined'&&['starting','running'].includes(followup?.status)))));
  if(!running){
    stopLiveTurnTimer();
    if(typeof messages!=='undefined'&&messages&&typeof messages.querySelector==='function'&&(messages.querySelector('.live-thinking-card')||messages.querySelector('.message.process[data-live="1"]'))&&typeof renderConversation==='function'){
      renderConversation()
    }
    return false
  }
  const nowMs=Date.now();
  if(typeof renderDetailUsage==='function')renderDetailUsage(current,nowMs);
  if(current?.team?.enabled&&current.team.status==='running'&&typeof renderTeamFlowBar==='function')renderTeamFlowBar(current);
  if(typeof liveTurnMetricsInfo==='function'){
    const info=liveTurnMetricsInfo(current,nowMs);
    const txt=info?.text||'';
    const tip=info?.title||'';
    if(typeof messages!=='undefined'&&messages&&typeof messages.querySelector==='function'){
      const procMetric=messages.querySelector('.message.process[data-live="1"] .process-pill-metrics');
      if(procMetric&&txt){
        procMetric.textContent=txt;
        procMetric.title=tip;
        procMetric.hidden=false
      }
      const thinkMetric=messages.querySelector('.live-thinking-metrics');
      if(thinkMetric&&txt){
        thinkMetric.textContent=txt;
        thinkMetric.title=tip;
        thinkMetric.hidden=false
      }
    }
  }
  return true
}

function stopLiveTurnTimer(){
  if(liveTurnTickTimer){
    clearInterval(liveTurnTickTimer);
    liveTurnTickTimer=null
  }
}

function syncLiveTurnTimer(){
  if(typeof setInterval!=='function')return null;
  const activeId=typeof selected!=='undefined'?selected:null;
  const isDraft=typeof draft!=='undefined'&&!!draft;
  const current=activeId&&!isDraft&&Array.isArray(tasks)?tasks.find(t=>t&&t.session_id===activeId):null;
  const running=!!(current&&(current.team?(current.team.status==='running'):(current.status==='running'||(typeof followup!=='undefined'&&['starting','running'].includes(followup?.status)))));
  if(!running){
    stopLiveTurnTimer();
    if(typeof messages!=='undefined'&&messages&&typeof messages.querySelector==='function'&&(messages.querySelector('.live-thinking-card')||messages.querySelector('.message.process[data-live="1"]'))&&typeof renderConversation==='function'){
      renderConversation()
    }
    return null
  }
  if(!liveTurnTickTimer){
    liveTurnTickTimer=setInterval(tickLiveTurnMetrics,1000);
    liveTurnTickTimer?.unref?.()
  }
  return liveTurnTickTimer
}

startRunningStaleTicker();
