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

function connectEvents(){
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
