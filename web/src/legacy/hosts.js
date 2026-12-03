// Host names and host-specific capabilities.

function providerName(provider){
  return provider==='team'?'多 Agent 协同':provider==='aiden_neon'?'Gemini Neon (Aiden)':provider==='trae'?'TRAE':provider==='claude'?'Claude':provider==='antigravity'?'Antigravity':'Codex'
}

function selectedProvider(){return tasks.find(x=>x.session_id===selected)?.provider}

function localBoard(){
  if(typeof Tatai!=='undefined'&&Tatai.computers&&typeof Tatai.computers.isActiveRemote==='function'&&Tatai.computers.isActiveRemote())return false;
  return ['127.0.0.1','localhost'].includes(location.hostname)
}

function claudeAppLink(task){
  return task?.provider==='claude'&&localBoard()&&/^local_[A-Za-z0-9-]{1,64}$/.test(task.desktop_local_id||'')?'claude://code/continue?session='+encodeURIComponent(task.desktop_local_id):''
}

function claudeSettings(){return confirmationBySession.get(selected)||{}}

function hookQueuedProvider(provider){return provider==='claude'||provider==='antigravity'}

function hostVerifyName(provider){return provider==='antigravity'?'Antigravity':'Claude App'}
