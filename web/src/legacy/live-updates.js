// Pushed change events and the fallback poll.

// Changes are pushed while the stream is up (then a slow safety poll); without it, poll quickly as before.
function schedulePoll(){
  clearTimeout(pollTimer);
  pollTimer=setTimeout(async()=>{await refresh();schedulePoll()},liveEvents?10000:2000)
}

function kick(){
  if(typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.markEventDirty==='function')Tatai.approvals.markEventDirty();
  if(typeof Tatai!=='undefined'&&Tatai.settings?.isOpen?.())Tatai.settings.refreshActive?.();
  clearTimeout(kickTimer);
  kickTimer=setTimeout(()=>{refresh()},120)
}

let lastEventAt=0,resumeQueued=false;

function connectEvents(){
  if(!Tatai.net.canStream())return;
  try{
    eventSource?.close();
    let last=null,missed=false;
    lastEventAt=Date.now();
    const source=eventSource=Tatai.net.events('/api/events');
    source.onopen=()=>{lastEventAt=Date.now()};
    source.addEventListener?.('ping',()=>{lastEventAt=Date.now()});
    source.onmessage=e=>{
      lastEventAt=Date.now();
      const wasLive=liveEvents;
      liveEvents=true;
      if((last!==null&&e.data!==last)||missed)kick();
      missed=false;
      last=e.data;
      if(!wasLive)schedulePoll()
    };
    source.onerror=()=>{if(liveEvents){liveEvents=false;schedulePoll()}missed=true}
  }catch(e){liveEvents=false}
}

function resume(){
  clearTimeout(kickTimer);
  kickTimer=null;
  if(!eventSource||eventSource.readyState===2||(Date.now()-lastEventAt>20000))connectEvents();
  if(typeof maybeMarkSelectedRead==='function')maybeMarkSelectedRead(false);
  if(typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.markEventDirty==='function')Tatai.approvals.markEventDirty();
  if(typeof Tatai!=='undefined'&&Tatai.settings?.isOpen?.())Tatai.settings.refreshActive?.();
  if(!resumeQueued){
    resumeQueued=true;
    Promise.resolve().then(()=>{
      resumeQueued=false;
      if(typeof refresh==='function')refresh();
      if(typeof selected!=='undefined'&&selected&&!(typeof draft!=='undefined'&&draft)){
        if(typeof refreshMessages==='function')refreshMessages();
        if(typeof refreshFollowup==='function')refreshFollowup()
      }
    })
  }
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

startRunningStaleTicker();
