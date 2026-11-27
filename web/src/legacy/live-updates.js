// Pushed change events and the fallback poll.

let lastHiddenKickAt=0,readSyncChannel=null;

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
  pollTimer=setTimeout(async()=>{await refresh();schedulePoll()},liveEvents?10000:2000)
}

function kick(){
  if(typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.markEventDirty==='function')Tatai.approvals.markEventDirty();
  if(typeof Tatai!=='undefined'&&Tatai.settings?.isOpen?.())Tatai.settings.refreshActive?.();
  clearTimeout(kickTimer);
  if(typeof document!=='undefined'&&document.visibilityState==='hidden'){
    const now=Date.now();
    if(now-lastHiddenKickAt>=250){
      lastHiddenKickAt=now;
      refresh();
      return
    }
  }
  kickTimer=setTimeout(()=>{refresh()},120)
}

function connectEvents(){
  ensureReadSyncChannel();
  if(!Tatai.net.canStream())return;
  try{
    eventSource?.close();
    let last=null,missed=false;
    const source=eventSource=Tatai.net.events('/api/events');
    source.onmessage=e=>{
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
  if(eventSource&&eventSource.readyState===2)connectEvents();
  if(typeof maybeMarkSelectedRead==='function')maybeMarkSelectedRead(false);
  kick()
}
