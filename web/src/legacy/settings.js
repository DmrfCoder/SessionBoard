// Model, effort and Antigravity transport settings of the composer.

let modelCatalogRequest=null;

async function loadModels(){
  modelCatalogRequest?.abort();
  if(typeof isShareGuest==='function'&&isShareGuest())return;
  const epoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const controller=new AbortController();
  modelCatalogRequest=controller;
  const stale=()=>controller.signal.aborted||(typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(epoch));
  try{
    const data=await fetchBoardJson('/api/models',{signal:controller.signal});
    if(stale())return;
    modelCatalog=data.models||[];
    globalThis.modelCatalog=modelCatalog;
    settingsSignature='';
    showTask()
  }catch(e){
    if(stale())return;
    modelCatalog=[];
    globalThis.modelCatalog=modelCatalog;
    settingsSignature='';
    showTask()
  }finally{if(modelCatalogRequest===controller)modelCatalogRequest=null}
}

const CLAUDE_MODELS=[['','默认模型'],['fable','Fable'],['opus','Opus'],['sonnet','Sonnet'],['haiku','Haiku']],CLAUDE_EFFORTS=[['','自动'],['low','低'],['medium','中'],['high','高'],['xhigh','超高'],['max','最大']];
const AGY_MODELS=[['','默认模型'],['gemini-4-neon-xhigh','Gemini 4 Neon · 超高'],['gemini-4-neon-high','Gemini 4 Neon · 高'],['gemini-4-neon-medium','Gemini 4 Neon · 中'],['gemini-4-carbon-high','Gemini 4 Carbon · 高'],['gemini-4-carbon-medium','Gemini 4 Carbon · 中'],['gemini-4-argon-high','Gemini 4 Argon · 高'],['gemini-4-hydrogen-xhigh','Gemini 4 Hydrogen · 超高'],['gemini-3.8-flash-high','Gemini 3.8 Flash · 高']],AGY_EFFORTS=CLAUDE_EFFORTS;

const antigravityTransportWrites=new Map();

function antigravityTransportKey(){
  return typeof activeComputerScope==='function'?activeComputerScope():''
}

function activeAntigravityTransportWrite(){
  const key=antigravityTransportKey(),entry=antigravityTransportWrites.get(key);
  if(entry?.until<=Date.now()){antigravityTransportWrites.delete(key);return null}
  return entry
}

function antigravityUsesCli(){
  const mode=activeAntigravityTransportWrite()?.mode||(typeof antigravityStatus!=='undefined'?antigravityStatus?.transport_mode:null);
  return mode==='cli'
}

function antigravitySidecarConnected(){
  return typeof antigravityStatus!=='undefined'&&!!antigravityStatus?.sidecar_connected
}

function antigravitySidecarTitle(){
  return (typeof antigravityStatus!=='undefined'&&antigravityStatus?.sidecar_title)||'SessionBoard App Bridge'
}

function renderAntigravityTransportControl(isAntigravity){
  const row=$('agy-transport-row');
  if(!row)return;
  row.hidden=!isAntigravity;
  if(!isAntigravity)return;
  const cli=antigravityUsesCli(),cur=$('agy-transport-current'),btn=$('agy-transport-switch');
  if(cur)cur.textContent=cli?'当前通道：本机 Turbo CLI':'当前通道：App 原会话直连';
  if(btn){
    const changing=activeAntigravityTransportWrite()?.until===Infinity;
    btn.textContent=changing?'正在切换…':cli?'切换为 App 原会话直连':'切换为本机 Turbo CLI';
    btn.dataset.targetMode=cli?'app':'cli';
    btn.disabled=changing;
    btn.classList?.toggle?.('is-action-busy',changing);
    btn.setAttribute?.('aria-busy',String(changing))
  }
}

async function saveComposerSetting(path,method,body,fallback,signal){
  const controller=new AbortController(),abort=()=>controller.abort();
  const timeout=globalThis.Tatai?.net?.isRelay||globalThis.Tatai?.computers?.isActiveRemote?.()?20000:8000;
  if(signal?.aborted)abort();
  else signal?.addEventListener('abort',abort,{once:true});
  const timer=setTimeout(abort,timeout);
  try{
    const response=await fetch(path,{method,headers:{'Content-Type':'application/json'},body:JSON.stringify(body),signal:controller.signal});
    const data=await readJson(response);
    if(!response.ok)throw Error(data.error||fallback);
    return data
  }catch(e){
    if(controller.signal.aborted&&!signal?.aborted)throw Error('等待保存响应超时，请核对设置后重试');
    throw e
  }finally{
    clearTimeout(timer);
    signal?.removeEventListener('abort',abort)
  }
}

function renderCurrentAntigravityTransport(){
  const isDraft=typeof draft!=='undefined'&&!selected&&draft?.host==='antigravity';
  const isSession=typeof selectedProvider==='function'&&selectedProvider()==='antigravity';
  if(isDraft&&typeof renderDraftComposer==='function')renderDraftComposer();
  else if(isSession&&typeof showTask==='function')showTask();
  else renderAntigravityTransportControl(isDraft||isSession)
}

async function switchAntigravityTransport(targetMode){
  const previous=activeAntigravityTransportWrite();
  if(previous?.until===Infinity)return;
  const key=antigravityTransportKey(),epoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const sameComputer=()=>typeof isCurrentComputerEpoch!=='function'||isCurrentComputerEpoch(epoch);
  const mode=targetMode||(antigravityUsesCli()?'app':'cli');
  const mutation={mode,until:Infinity};
  antigravityTransportWrites.set(key,mutation);
  renderAntigravityTransportControl(true);
  renderCurrentAntigravityTransport();
  try{
    const data=await saveComposerSetting('/api/antigravity-transport','POST',{mode},'切换通道失败');
    mutation.mode=data.antigravity?.transport_mode||mode;
    mutation.until=Date.now()+12000;
    setTimeout(()=>{if(antigravityTransportWrites.get(key)===mutation)antigravityTransportWrites.delete(key)},12000)?.unref?.();
    if(!sameComputer())return;
    if(typeof antigravityStatus!=='undefined')antigravityStatus=data.antigravity||{...(antigravityStatus||{}),transport_mode:mode};
    if((!selected&&typeof draft!=='undefined'&&draft?.host==='antigravity')||(typeof selectedProvider==='function'&&selectedProvider()==='antigravity')){
      chosenModel='';
      chosenEffort='';
      settingsSignature='';
      if(typeof draft!=='undefined'&&draft&&!selected){
        draft.model='';
        draft.effort='';
        if(typeof renderDraftIntro==='function')renderDraftIntro();
        if(typeof renderDraftComposer==='function')renderDraftComposer()
      }else if(typeof showTask==='function')showTask()
    }
    if(typeof refresh==='function')void refresh()
  }catch(e){
    if(previous?.until>Date.now())antigravityTransportWrites.set(key,previous);
    else antigravityTransportWrites.delete(key);
    const message='切换通道失败：'+e.message;
    if(globalThis.Tatai?.toast?.show)globalThis.Tatai?.toast?.show?.(message,'error');
    else if(sameComputer()&&typeof draft!=='undefined'&&draft?.host==='antigravity'&&!selected){
      draft.error=message;
      if(typeof renderDraftComposer==='function')renderDraftComposer()
    }else if(sameComputer()&&typeof selectedProvider==='function'&&selectedProvider()==='antigravity'){
      followup={...(followup||{}),notice:message};
      if(typeof showTask==='function')showTask()
    }else if(typeof showListNotice==='function')showListNotice(message)
  }finally{
    if(sameComputer())renderCurrentAntigravityTransport()
  }
}

function realModelId(id){
  if(typeof id!=='string')return '';
  const s=id.trim();
  return !s||/[<>]/.test(s)||/^(synthetic|unknown|none|null|undefined|n\/a)$/i.test(s)?'':s
}

function claudeModelName(id){
  id=realModelId(id);
  if(!id)return '';
  const known=CLAUDE_MODELS.slice(1).find(x=>x[0]===id.toLowerCase());
  if(known)return known[1];
  const m=/^claude-([a-z]+)-(\d+)(?:-(\d+))?/i.exec(id);
  return m?m[1][0].toUpperCase()+m[1].slice(1).toLowerCase()+' '+m[2]+(m[3]&&m[3].length<3?'.'+m[3]:''):id
}

function renderSettings(task){
  const provider=task?.provider||'codex',taskModel=realModelId(task?.model);
  if(provider==='claude'||provider==='antigravity'){
    const agy=provider==='antigravity',agyApp=agy&&!antigravityUsesCli(),models=agy?AGY_MODELS:CLAUDE_MODELS,efforts=agy?AGY_EFFORTS:CLAUDE_EFFORTS;
    const curModelText=agy?(antigravityModelName(taskModel)||'默认模型'):(claudeModelName(taskModel)||'默认模型');
    const missingEffortLabel=agy?(typeof uiText==='function'?uiText('hosts.antigravityEffortUnknown','深度未知'):'深度未知'):'自动';
    const curEffortText=(efforts.slice(1).find(x=>x[0]===task?.effort)?.[1])||task?.effort||missingEffortLabel;
    const selModelText=chosenModel?((models.find(x=>x[0]===chosenModel)?.[1])||chosenModel):curModelText;
    const selEffortText=chosenEffort?((efforts.find(x=>x[0]===chosenEffort)?.[1])||chosenEffort):curEffortText;
    $('settings-summary').textContent=agyApp?(curModelText&&curModelText!=='默认模型'?curModelText+' · App 直连':'App 原会话直连'):(selModelText+' · '+selEffortText);
    const signature=[selected,provider,agyApp?'app':'cli',taskModel,task?.effort,chosenModel,chosenEffort].join('/');
    if(signature===settingsSignature)return;
    settingsSignature=signature;
    const model=$('model-select'),effort=$('effort-select');
    model.replaceChildren(new Option('沿用当前'+(taskModel?' · '+curModelText:''),''),...models.slice(1).map(([v,t])=>new Option(t,v)));
    model.value=chosenModel;
    effort.replaceChildren(new Option('沿用当前 · '+curEffortText,''),...efforts.slice(1).map(([v,t])=>new Option(t,v)));
    effort.value=chosenEffort;
    return;
  }
  const modelName=chosenModel||taskModel||'任务模型',effortName=chosenEffort||task?.effort||'自动';
  $('settings-summary').textContent=modelName+' · '+effortName;
  const signature=[selected,provider,taskModel,task?.effort,chosenModel,chosenEffort,modelCatalog.map(x=>x.id+':'+x.efforts.join(',')).join('|')].join('/');
  if(signature===settingsSignature)return;
  settingsSignature=signature;
  const model=$('model-select'),effort=$('effort-select');
  model.replaceChildren(new Option('沿用当前'+(taskModel?' · '+taskModel:''), ''),...modelCatalog.map(x=>new Option(x.name,x.id)));
  model.value=chosenModel;
  const selectedModel=modelCatalog.find(x=>x.id===(chosenModel||taskModel));
  const currentLabel=chosenModel?'模型默认 · '+(selectedModel?.default_effort||'自动'):'沿用当前'+(task?.effort?' · '+task.effort:'');
  effort.replaceChildren(new Option(currentLabel,''),...(selectedModel?.efforts||[]).map(x=>new Option(x,x)));
  effort.value=chosenEffort;
}

// Mirror each hidden <select> as a row of chips: the select keeps the state and change handlers, the chips are the visible control.
function chipLabel(option){
  const text=String(option.text||''),i=text.indexOf(' · ');
  if(option.value==='')return i>=0?{main:'沿用',sub:text.slice(i+3)}:{main:text==='自动'?'自动':'默认',sub:''};
  return {main:i>=0?text.slice(0,i):text,sub:i>=0?text.slice(i+3):''}
}

function syncSettingChips(){
  for(const [selectId,groupId] of [['model-select','model-chips'],['effort-select','effort-chips']]){
    const select=$(selectId),group=$(groupId);
    if(!select||!group)continue;
    const options=Array.from(select.options||select.children||[]),value=select.value||'',disabled=!!select.disabled;
    const signature=JSON.stringify([options.map(o=>[o.value,o.text]),value,disabled]);
    if(group.dataset.signature===signature)continue;
    group.dataset.signature=signature;
    group.replaceChildren(...options.map(option=>{
      const b=document.createElement('button'),label=chipLabel(option),active=(option.value||'')===value;
      b.type='button';
      b.className='chip'+(option.value===''?' chip-inherit':'')+(active?' active':'');
      b.dataset.value=option.value||'';
      b.disabled=disabled;
      b.title=option.text||'';
      b.setAttribute('role','radio');
      b.setAttribute('aria-checked',String(active));
      const main=document.createElement('span');
      main.className='chip-main';
      main.textContent=label.main;
      b.append(main);
      if(label.sub){
        const sub=document.createElement('span');
        sub.className='chip-sub';
        sub.textContent=label.sub;
        b.append(sub)
      }
      b.addEventListener('click',()=>{
        if(b.disabled||select.value===b.dataset.value)return;
        select.value=b.dataset.value;
        select.dispatchEvent(new Event('change'))
      });
      return b
    }))
  }
  const hint=$('settings-hint'),title=String($('settings-toggle')?.title||''),m=/（([^（）]*下一条消息[^（）]*)）/.exec(title);
  if(hint){
    const isAgyApp=((typeof selectedProvider==='function'&&selectedProvider()==='antigravity')||(typeof draft!=='undefined'&&!!draft&&!selected&&draft.host==='antigravity'))&&!antigravityUsesCli();
    const msg=m?m[1]:(isAgyApp&&$('model-select')?.title?$('model-select').title:'');
    hint.textContent=msg;
    hint.hidden=!msg
  }
}
