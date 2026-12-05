// Composer per host: execution state text, Claude and Antigravity controls, stop and cancel.

function antigravityModelName(id){
  id=realModelId(id);
  if(!id)return '';
  const tiers={low:'低',medium:'中',high:'高',xhigh:'超高',max:'最大'},m=/^gemini-(\d+(?:\.\d+)?)(?:-([a-z0-9-]+))?$/i.exec(id);
  if(!m)return id==='auto'?'Auto':id==='pro'?'Gemini Pro':id==='flash'?'Gemini Flash':id;
  const parts=(m[2]||'').split('-').filter(Boolean),tier=parts.length>1&&tiers[parts.at(-1).toLowerCase()]?tiers[parts.pop().toLowerCase()]:'',fam=parts.map(w=>w[0].toUpperCase()+w.slice(1).toLowerCase()).join(' ');
  return 'Gemini '+m[1]+(fam?' '+fam:'')+(tier?' · '+tier:'')
}

function isStaleFollowup(task,f){
  return !!(f&&['failed','canceled','completed'].includes(f.status)&&!f.confirmation_pending&&Number.isFinite(f.updated_at)&&Math.max(Number(task?.prompt_at||0),task?.status==='completed'?Number(task?.last_activity_at||0)-2:0)>f.updated_at+2)
}

const PROMISED_QUESTION_CARD_RE=/(?:请|先|待你)[^。\n]{0,36}(?:问题卡片|提问卡片|下方卡片|选项卡片)|在(?:下方)?(?:问题卡片|提问卡片|下方卡片|选项卡片)[^。\n]{0,24}(?:确认|选择|作答|勾选|拍板)|请(?:在下方)?[^。\n]{0,45}(?:确认|选择|拍板)[^。\n]{0,36}(?:细节|细节点|问题|选项|方案|事项)[：:]\s*$/;
const NUDGE_MISSING_QUESTION_PROMPT='你上一条回复末尾提示在问题卡片确认，但未实际调用结构化提问工具；请不要重复输出上文已写过的方案正文，直接调用提问工具补发对应的问题卡片。';
const RETRY_INTERRUPTED_TURN_PROMPT='上一轮执行因异常中断，请直接重试并继续完成上一条请求。';
const TRANSCRIPT_SYSTEM_ERROR_PREFIX='系统重试/异常：';

function trailingTranscriptSystemError(msgs){
  if(!Array.isArray(msgs)||!msgs.length)return null;
  const last=msgs[msgs.length-1];
  if(!last||last.role!=='assistant'||typeof last.text!=='string')return null;
  if(last.phase&&last.phase!=='commentary'&&!last.tool_only)return null;
  if(!last.text.startsWith(TRANSCRIPT_SYSTEM_ERROR_PREFIX))return null;
  const detail=last.text.slice(TRANSCRIPT_SYSTEM_ERROR_PREFIX.length).trim();
  return {error:detail||last.text,message:last}
}

function didFollowupPromptLand(f,msgs){
  if(!f||!Array.isArray(msgs)||!msgs.length)return false;
  if(f.client_request_id&&msgs.some(m=>m?.role==='user'&&m.request_id&&m.request_id===f.client_request_id))return true;
  let lastUserIdx=-1;
  for(let i=msgs.length-1;i>=0;i--){
    if(msgs[i]?.role==='user'){lastUserIdx=i;break}
  }
  if(lastUserIdx<0)return false;
  const lastUser=msgs[lastUserIdx];
  const orig=typeof f.original_prompt==='string'?f.original_prompt.trim():'';
  const after=msgs.slice(lastUserIdx+1);
  const hasFinalAfter=after.some(m=>m?.role==='assistant'&&m.phase==='final_answer'&&!m.tool_only);
  const tailAfterErr=!!trailingTranscriptSystemError(after);
  if(orig&&typeof lastUser.text==='string'&&(lastUser.text===orig||lastUser.text.includes(orig))){
    if(!hasFinalAfter||tailAfterErr)return true
  }
  if(!orig&&Array.isArray(f.image_ids)&&f.image_ids.length&&Array.isArray(lastUser.images)&&lastUser.images.length){
    if(!hasFinalAfter||tailAfterErr)return true
  }
  return false
}

function retryableTurnError(task){
  if(!task)return null;
  if(typeof draft!=='undefined'&&draft)return null;
  const sid=task.session_id||(typeof selected!=='undefined'?selected:'');
  if(!sid||(typeof selected!=='undefined'&&selected&&sid!==selected))return null;
  if(task.provider==='trae')return null;
  if(typeof isShareGuest==='function'&&isShareGuest()&&typeof shareGuestInfo==='function'&&shareGuestInfo()?.mode!=='chat')return null;
  const rawFollowup=typeof followup!=='undefined'?followup:null;
  const activeFollowup=isStaleFollowup(task,rawFollowup)?null:rawFollowup;
  if(task.status==='running')return null;
  if(['starting','running','waiting_relay','waiting_session','needs_approval'].includes(activeFollowup?.status))return null;
  if(activeFollowup?.confirmation_pending)return null;
  const optList=typeof optimisticItems==='function'?optimisticItems(sid):[];
  if(optList.some(x=>['pending','sending','queued'].includes(x.state)))return null;
  if(typeof queuedMessages!=='undefined'&&Array.isArray(queuedMessages)&&queuedMessages.length)return null;
  const msgs=typeof serverMessages!=='undefined'&&Array.isArray(serverMessages)?serverMessages:[];

  if(task.team?.enabled){
    if(task.team.status==='running'||task.team.status==='paused_checkpoint')return null;
    const teamErr=typeof task.team.last_error==='string'?task.team.last_error.trim():'';
    if(task.team.status==='failed'||teamErr||(activeFollowup?.status==='failed'&&!activeFollowup?.stopped)){
      return {
        source:'team_failed',
        mode:'retry_team',
        error:teamErr||activeFollowup?.error||'多模型协同执行失败',
        prompt:'',
        imageIds:[],
        retryOf:'',
        model:'',
        effort:'',
      }
    }
    return null
  }

  if(activeFollowup?.status==='failed'){
    if(activeFollowup.stopped||activeFollowup.delivery_uncertain)return null;
    const matchedOpt=(activeFollowup.client_request_id&&optList.find(x=>x.state==='failed'&&x.requestId===activeFollowup.client_request_id))
      ||optList.slice().reverse().find(x=>x.state==='failed'&&Array.isArray(x.photos)&&x.photos.length);
    if(matchedOpt){
      return {source:'optimistic',mode:'resend',error:activeFollowup.error||matchedOpt.error||'发送失败',optimisticItem:matchedOpt}
    }
    const errText=activeFollowup.error||'执行失败';
    const landed=didFollowupPromptLand(activeFollowup,msgs);
    const origPrompt=typeof activeFollowup.original_prompt==='string'?activeFollowup.original_prompt.trim():'';
    const origImageIds=Array.isArray(activeFollowup.image_ids)?activeFollowup.image_ids.filter(x=>typeof x==='string'&&x):[];
    if(!landed&&(origPrompt||origImageIds.length)){
      return {
        source:'followup_unlanded',
        mode:'resend',
        error:errText,
        prompt:origPrompt,
        imageIds:origImageIds,
        retryOf:activeFollowup.client_request_id||'',
        model:activeFollowup.model||'',
        effort:activeFollowup.effort||'',
      }
    }
    return {
      source:'followup_landed',
      mode:'continue',
      error:errText,
      prompt:RETRY_INTERRUPTED_TURN_PROMPT,
      imageIds:[],
      retryOf:'',
      model:activeFollowup.model||'',
      effort:activeFollowup.effort||'',
    }
  }

  const hostErr=typeof task.last_error==='string'?task.last_error.trim():'';
  const tailErr=trailingTranscriptSystemError(msgs);
  if(hostErr||tailErr){
    return {
      source:'host_error',
      mode:'continue',
      error:hostErr||tailErr.error,
      prompt:RETRY_INTERRUPTED_TURN_PROMPT,
      imageIds:[],
      retryOf:'',
      model:'',
      effort:'',
    }
  }
  return null
}

function syncRetryTurnButton(task){
  const btn=$('retry-turn-btn');
  if(!btn)return;
  const info=retryableTurnError(task);
  if(!info){
    btn.hidden=true;
    btn.disabled=false;
    delete btn.dataset.mode;
    btn.title='';
    return
  }
  const isBusy=typeof busy!=='undefined'&&!!busy;
  btn.hidden=false;
  btn.disabled=isBusy;
  btn.dataset.mode=info.mode||'continue';
  btn.textContent=isBusy?'重试中…':'重试';
  btn.title=info.mode==='resend'?'重新发送上次失败的消息':'重试因异常中断的上一轮执行'
}

function retryFailedTurn(){
  const id=typeof selected!=='undefined'?selected:'';
  if(!id||(typeof busy!=='undefined'&&busy))return;
  const task=typeof tasks!=='undefined'&&Array.isArray(tasks)?tasks.find(x=>x.session_id===id):null;
  const info=retryableTurnError(task);
  if(!info)return;
  if(info.source==='team_failed'&&typeof retryTeamSession==='function'){
    if(task?.team?.last_error)task.team.last_error='';
    if(task&&task.last_error)task.last_error='';
    retryTeamSession(id);
    return
  }
  if(info.source==='optimistic'&&info.optimisticItem){
    const target=info.optimisticItem;
    target.retryOf=target.requestId;
    target.retryFreshId=true;
    if(typeof sendFollowup==='function')sendFollowup(target);
    return
  }
  if(task&&task.last_error)task.last_error='';
  if(task?.team?.last_error)task.team.last_error='';
  const isGuest=typeof isShareGuest==='function'&&isShareGuest();
  const item={
    sessionId:id,
    requestId:typeof newRequestId==='function'?newRequestId():('retry-'+Date.now()),
    text:info.prompt,
    photos:[],
    imageIds:Array.isArray(info.imageIds)?info.imageIds.slice():[],
    quote:null,
    model:isGuest?'':((typeof chosenModel!=='undefined'&&chosenModel)?chosenModel:(info.model||'')),
    effort:isGuest?'':((typeof chosenEffort!=='undefined'&&chosenEffort)?chosenEffort:(info.effort||'')),
    retryOf:info.retryOf||'',
    state:'pending',
    error:'',
    baselineCount:typeof serverMessages!=='undefined'&&Array.isArray(serverMessages)?serverMessages.length:0,
    createdAt:Date.now()/1000,
  };
  item.baselineMatches=typeof landedCount==='function'?landedCount(item):0;
  if(typeof optimisticItems==='function')optimisticItems(id).push(item);
  if(typeof renderConversation==='function')renderConversation();
  if(typeof conversationScroller!=='undefined'&&conversationScroller?.latest)conversationScroller.latest();
  if(typeof showTask==='function')showTask();
  else if(typeof renderComposer==='function')renderComposer(task);
  if(typeof sendFollowup==='function')sendFollowup(item)
}

function isProcessMessage(m){
  return !!(m&&m.role==='assistant'&&((m.phase&&m.phase!=='final_answer')||(!String(m.text||'').trim()&&Array.isArray(m.tool_steps)&&m.tool_steps.length>0)))
}

function missingQuestionCardTurn(task){
  if(!task||task.status!=='completed')return false;
  if(task.provider!=='antigravity'&&task.provider!=='claude')return false;
  if(typeof selected!=='undefined'&&selected&&task.session_id&&task.session_id!==selected)return false;
  if(typeof draft!=='undefined'&&draft)return false;
  if(typeof questionGroups!=='undefined'&&Array.isArray(questionGroups)&&questionGroups.length)return false;
  const rawFollowup=typeof followup!=='undefined'?followup:null;
  if(rawFollowup?.confirmation_pending)return false;
  if(['starting','running','waiting_relay','waiting_session'].includes(rawFollowup?.status))return false;
  if(typeof optimisticItems==='function'&&optimisticItems(task.session_id).some(x=>['pending','sending','queued'].includes(x.state)))return false;
  const msgs=typeof serverMessages!=='undefined'&&Array.isArray(serverMessages)?serverMessages:[];
  let last=null;
  for(let i=msgs.length-1;i>=0;i--){
    if(!isProcessMessage(msgs[i])){last=msgs[i];break}
  }
  if(!last||last.role!=='assistant')return false;
  const tail=String(last.text||'').trim().slice(-360);
  return !!tail&&PROMISED_QUESTION_CARD_RE.test(tail)
}

function syncQuestionReopenButton(task){
  const reopenBtn=$('reopen-question-btn');
  if(!reopenBtn)return;
  const groups=typeof questionGroups!=='undefined'&&Array.isArray(questionGroups)?questionGroups:[];
  const isDismissed=groups.length>0&&typeof isQuestionDismissed==='function'&&isQuestionDismissed();
  if(isDismissed){
    const totalQ=groups.reduce((sum,g)=>sum+(Array.isArray(g?.questions)?g.questions.length:0),0);
    reopenBtn.hidden=false;
    reopenBtn.dataset.mode='reopen';
    reopenBtn.textContent='展开待回答问题'+(totalQ>1?' ('+totalQ+')':'');
    reopenBtn.title='展开待回答问题卡片';
    return
  }
  if(missingQuestionCardTurn(task)){
    reopenBtn.hidden=false;
    reopenBtn.dataset.mode='nudge-question';
    reopenBtn.textContent='补发问题卡片';
    reopenBtn.title='模型上轮提示在问题卡片确认但漏调了提问工具，点击一键让模型补发问题卡片';
    return
  }
  reopenBtn.hidden=true;
  delete reopenBtn.dataset.mode;
  reopenBtn.title=''
}

function nudgeMissingQuestionCard(){
  const id=typeof selected!=='undefined'?selected:'';
  if(!id||(typeof busy!=='undefined'&&busy))return;
  const task=typeof tasks!=='undefined'&&Array.isArray(tasks)?tasks.find(x=>x.session_id===id):null;
  if(!missingQuestionCardTurn(task))return;
  const item={
    sessionId:id,
    requestId:typeof newRequestId==='function'?newRequestId():('nudge-'+Date.now()),
    text:NUDGE_MISSING_QUESTION_PROMPT,
    photos:[],
    imageIds:[],
    quote:null,
    model:typeof chosenModel!=='undefined'?chosenModel:'',
    effort:typeof chosenEffort!=='undefined'?chosenEffort:'',
    state:'pending',
    error:'',
    baselineCount:typeof serverMessages!=='undefined'&&Array.isArray(serverMessages)?serverMessages.length:0,
    createdAt:Date.now()/1000,
  };
  item.baselineMatches=typeof landedCount==='function'?landedCount(item):0;
  if(typeof optimisticItems==='function')optimisticItems(id).push(item);
  if(typeof renderConversation==='function')renderConversation();
  if(typeof conversationScroller!=='undefined'&&conversationScroller?.latest)conversationScroller.latest();
  if(typeof showTask==='function')showTask();
  else if(typeof renderComposer==='function')renderComposer(task);
  if(typeof sendFollowup==='function')sendFollowup(item)
}

function antigravityStateText(task){
  const activeFollowup=isStaleFollowup(task,followup)?null:followup;
  if(questionGroups.length&&typeof isQuestionDismissed==='function'&&isQuestionDismissed())return '已收起待回答问题卡片，可点击右侧重新展开作答。';
  if(questionGroups.some(g=>!(g?.desktop_only===true&&g?.can_continue_from_board!==true)))return 'Antigravity 正在等待回答，请在问题框中选择或填写。';
  if(Number(task?.pending_approvals)>0)return uiText('approvals.waitingInBoard','{host} 正在等待你在上方审批卡中处理。',{host:'Antigravity'});
  if((task?.desktop_awaiting_question||questionGroups.some(g=>g?.desktop_only===true&&g?.can_continue_from_board!==true))&&task?.status==='running')return 'Antigravity 正在桌面端等待你回答提问。';
  const appMode=!antigravityUsesCli();
  if(activeFollowup?.status==='waiting_session')return activeFollowup.notice||(appMode?'已排队：Antigravity 当前这一轮结束时自动在原会话继续。':'已排队：Antigravity 当前这一轮结束时立即通过 CLI 自动接力执行。');
  if(activeFollowup?.status==='waiting_relay')return activeFollowup.notice||'正在连接 Antigravity 桌面端桥接…';
  if(['starting','running'].includes(activeFollowup?.status))return appMode?'追问正在 Antigravity 桌面端原会话执行…':'追问正在通过本机 agy CLI 执行，回复会自动显示在上方。';
  if(activeFollowup?.status==='failed')return '上次追问：'+(activeFollowup.error||'失败');
  if(activeFollowup?.status==='canceled')return '已取消排队的追问。';
  if(task?.status==='running')return '';
  const hostErrInfo=retryableTurnError(task);
  if(hostErrInfo?.source==='host_error')return '执行异常中断：'+hostErrInfo.error;
  if(missingQuestionCardTurn(task))return '模型上轮提示在问题卡片确认但漏调了提问工具，可点击右侧「补发问题卡片」。';
  if(activeFollowup?.notice)return activeFollowup.notice;
  if(appMode&&!antigravitySidecarConnected())return '首次使用请打开 Antigravity 桌面端 → 左侧 Automations 面板 → 启用「'+antigravitySidecarTitle()+'」。';
  return '';
}

function claudeStateText(task){
  if(task?.provider==='antigravity')return antigravityStateText(task);
  const activeFollowup=isStaleFollowup(task,followup)?null:followup;
  if(questionGroups.length)return (typeof isQuestionDismissed==='function'&&isQuestionDismissed())?'已收起待回答问题卡片，可点击右侧重新展开作答。':'Claude 正在等待回答，请在问题框中选择或填写。';
  if(Number(task?.pending_approvals)>0)return uiText('approvals.waitingInBoard','{host} 正在等待你在上方审批卡中处理。',{host:'Claude'});
  if(task?.needs_approval)return 'Claude 正在等待你在桌面 App 中审批。';
  if(task?.needs_input&&task?.status==='running')return 'Claude 正在等待你在桌面 App 中处理。';
  if(activeFollowup?.status==='waiting_session')return activeFollowup.notice||'已排队：Claude 当前这一轮结束时立即通过 CLI 自动接力执行。';
  if(['starting','running'].includes(activeFollowup?.status))return '追问正在通过本机 Claude CLI 执行，回复会自动显示在上方。';
  if(activeFollowup?.status==='failed')return '上次追问：'+(activeFollowup.error||'失败');
  if(activeFollowup?.status==='canceled')return '已取消排队的追问。';
  if(task?.status==='running')return '';
  const hostErrInfo=retryableTurnError(task);
  if(hostErrInfo?.source==='host_error')return '执行异常中断：'+hostErrInfo.error;
  if(missingQuestionCardTurn(task))return '模型上轮提示在问题卡片确认但漏调了提问工具，可点击右侧「补发问题卡片」。';
  return activeFollowup?.notice||'';
}

let queuedEditDraft='';
const QUEUED_SEND_SVG='<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 8h10"/><path d="M9 4l4 4-4 4"/></svg>';
const QUEUED_EDIT_SVG='<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.55" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11.3 2.7a1.5 1.5 0 0 1 2.1 2.1L5.6 12.6 2.5 13.5l.9-3.1 7.9-7.7Z"/></svg>';
const QUEUED_DEL_SVG='<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.55" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 4.5h10"/><path d="M6 4.5V3a1 1 0 0 1 1-1h2a1 1 0 0 1 1 1v1.5"/><path d="M4.5 4.5l.6 8.2a1.3 1.3 0 0 0 1.3 1.3h3.2a1.3 1.3 0 0 0 1.3-1.3l.6-8.2"/></svg>';

function currentQueuedItems(task){
  const sid=task?.session_id||(typeof selected!=='undefined'?selected:'');
  if(!sid||(typeof draft!=='undefined'&&draft))return [];
  if(typeof isShareGuest==='function'&&isShareGuest())return [];
  if(task?.provider==='trae')return [];
  const optList=typeof optimisticItems==='function'?optimisticItems(sid):[];
  const optById=new Map(optList.map(x=>[x.requestId,x]));
  const serverList=typeof queuedMessages!=='undefined'&&Array.isArray(queuedMessages)?queuedMessages:[];
  const out=[];
  const seen=new Set();
  for(const row of serverList){
    if(!row||!row.request_id)continue;
    seen.add(row.request_id);
    const local=optById.get(row.request_id);
    out.push({
      request_id:row.request_id,
      text:typeof row.text==='string'?row.text:(local?.text||''),
      images:Array.isArray(row.images)?row.images:(Array.isArray(local?.images)?local.images:[]),
      localPhotos:Array.isArray(local?.photos)?local.photos:[],
      quote:row.quote||local?.quote||null,
      pendingSend:false,
    });
  }
  for(const item of optList){
    if(!item||!item.requestId||seen.has(item.requestId))continue;
    if(item.willQueue!==true||!['pending','sending','queued'].includes(item.state))continue;
    seen.add(item.requestId);
    out.push({
      request_id:item.requestId,
      text:typeof item.text==='string'?item.text:'',
      images:Array.isArray(item.images)?item.images:[],
      localPhotos:Array.isArray(item.photos)?item.photos:[],
      quote:item.quote||null,
      pendingSend:item.state!=='queued',
    });
  }
  return out;
}

function toggleQueuedPanelCollapsed(){
  if(typeof queuedCollapsed==='undefined')return;
  queuedCollapsed=!queuedCollapsed;
  const current=typeof tasks!=='undefined'&&Array.isArray(tasks)?tasks.find(x=>x.session_id===selected):null;
  renderQueuedPanel(current);
}

function buildQueuedThumbs(entry){
  const localPhotos=Array.isArray(entry.localPhotos)?entry.localPhotos:[];
  const serverImages=Array.isArray(entry.images)?entry.images:[];
  const count=Math.max(localPhotos.length,serverImages.length);
  if(!count)return null;
  const strip=document.createElement('div');
  strip.className='queued-thumbs';
  const thumbRefs=[];
  const openThumbGallery=(clickedIdx,shownUrl,alt)=>{
    if(typeof openLightbox!=='function')return;
    const gallery=[];
    let startIdx=0;
    for(let j=0;j<count;j++){
      const ref=thumbRefs[j];
      const fallbackAlt=serverImages[j]?.alt||localPhotos[j]?.file?.name||('图片 '+(j+1));
      const u=j===clickedIdx?shownUrl:(localPhotos[j]?.url||ref?.img?.currentSrc||ref?.img?.src||'');
      if(!u)continue;
      if(j===clickedIdx)startIdx=gallery.length;
      gallery.push({src:u,alt:ref?.alt||fallbackAlt});
    }
    if(gallery.length>1)openLightbox(shownUrl,alt,gallery,startIdx,{swipe:true});
    else openLightbox(shownUrl,alt);
  };
  const visible=Math.min(count,4);
  for(let i=0;i<visible;i++){
    const photo=localPhotos[i];
    const meta=serverImages[i];
    const thumb=document.createElement('button');
    thumb.type='button';
    thumb.className='queued-thumb';
    const alt=meta?.alt||photo?.file?.name||('图片 '+(i+1));
    thumb.title=alt;
    thumb.setAttribute('aria-label',alt);
    const img=document.createElement('img');
    img.alt=alt;
    img.decoding='async';
    const refIdx=thumbRefs.length;
    thumbRefs.push({img,localUrl:photo?.url||'',alt});
    if(photo?.url){
      img.src=photo.url;
      thumb.addEventListener('click',()=>openThumbGallery(refIdx,photo.url,alt));
    }else if(meta?.url){
      if(typeof attachManagedImage==='function'){
        attachManagedImage(img,thumb,meta.url,{lazy:false});
      }else{
        img.src=meta.url;
      }
      thumb.addEventListener('click',()=>{
        const shown=img.currentSrc||img.src||'';
        if(shown)openThumbGallery(refIdx,shown,alt);
        else if(typeof Tatai!=='undefined'&&Tatai.net?.image)Tatai.net.image(meta.url,url=>openThumbGallery(refIdx,url,alt));
      });
    }
    thumb.append(img);
    strip.append(thumb);
  }
  if(count>visible){
    const more=document.createElement('span');
    more.className='queued-thumb-more';
    more.textContent='+'+(count-visible);
    strip.append(more);
  }
  return strip;
}

function renderQueuedPanel(task){
  const panel=$('queued-panel');
  if(!panel)return false;
  const items=currentQueuedItems(task);
  if(!items.length){
    panel.hidden=true;
    panel.dataset.sig='';
    if(typeof queuedEditingId!=='undefined'&&queuedEditingId){queuedEditingId=null;queuedEditDraft=''}
    return false;
  }
  if(typeof queuedEditingId!=='undefined'&&queuedEditingId&&!items.some(x=>x.request_id===queuedEditingId)){
    queuedEditingId=null;
    queuedEditDraft='';
  }
  const collapsed=typeof queuedCollapsed!=='undefined'?!!queuedCollapsed:false;
  const editingId=typeof queuedEditingId!=='undefined'?queuedEditingId:null;
  const busyId=typeof queuedBusyId!=='undefined'?queuedBusyId:null;
  const countEl=$('queued-count'),toggleBtn=$('queued-toggle'),listEl=$('queued-list'),subEl=$('queued-sub');
  if(countEl)countEl.textContent=String(items.length);
  if(subEl)subEl.textContent='本轮结束后自动发送';
  if(toggleBtn)toggleBtn.setAttribute('aria-expanded',String(!collapsed));
  panel.classList.toggle('is-collapsed',collapsed);
  panel.hidden=false;
  if(listEl)listEl.hidden=collapsed;
  const sig=JSON.stringify([
    collapsed,
    editingId,
    busyId,
    items.map(x=>[x.request_id,x.text,x.pendingSend,(x.localPhotos||[]).map(p=>p.url),(x.images||[]).map(im=>im.url)]),
  ]);
  if(panel.dataset.sig===sig)return true;
  panel.dataset.sig=sig;
  if(!listEl||collapsed)return true;
  const rows=items.map(entry=>{
    const row=document.createElement('div');
    row.className='queued-item'+(entry.pendingSend?' is-pending':'')+(editingId===entry.request_id?' is-editing':'');
    row.dataset.requestId=entry.request_id;
    const thumbs=buildQueuedThumbs(entry);
    if(thumbs)row.append(thumbs);
    if(editingId===entry.request_id){
      const editWrap=document.createElement('div');
      editWrap.className='queued-edit-wrap';
      const ta=document.createElement('textarea');
      ta.className='queued-edit-input';
      ta.rows=2;
      ta.value=queuedEditDraft!==''?queuedEditDraft:entry.text;
      ta.placeholder='编辑排队消息内容…';
      ta.disabled=busyId===entry.request_id;
      ta.addEventListener('input',()=>{queuedEditDraft=ta.value});
      ta.addEventListener('keydown',ev=>{
        if(ev.key==='Escape'){
          ev.preventDefault();
          queuedEditingId=null;
          queuedEditDraft='';
          renderQueuedPanel(task);
        }else if(ev.key==='Enter'&&(ev.metaKey||ev.ctrlKey)){
          ev.preventDefault();
          saveEditedQueuedMessage(entry.request_id,ta.value);
        }
      });
      const btns=document.createElement('div');
      btns.className='queued-edit-actions';
      const cancelBtn=document.createElement('button');
      cancelBtn.type='button';
      cancelBtn.className='queued-edit-cancel';
      cancelBtn.textContent='取消';
      cancelBtn.disabled=busyId===entry.request_id;
      cancelBtn.addEventListener('click',()=>{
        queuedEditingId=null;
        queuedEditDraft='';
        renderQueuedPanel(task);
      });
      const saveBtn=document.createElement('button');
      saveBtn.type='button';
      saveBtn.className='queued-edit-save';
      saveBtn.textContent=busyId===entry.request_id?'保存中…':'保存';
      saveBtn.disabled=busyId===entry.request_id;
      saveBtn.addEventListener('click',()=>saveEditedQueuedMessage(entry.request_id,ta.value));
      btns.append(cancelBtn,saveBtn);
      editWrap.append(ta,btns);
      row.append(editWrap);
      if(typeof requestAnimationFrame==='function')requestAnimationFrame(()=>{ta.focus();ta.setSelectionRange?.(ta.value.length,ta.value.length)});
    }else{
      const textWrap=document.createElement('div');
      textWrap.className='queued-item-text'+(entry.text?'':' is-empty');
      const display=entry.text||(entry.images.length||entry.localPhotos.length?'（仅图片消息）':'（空消息）');
      textWrap.textContent=display;
      textWrap.title=entry.text||display;
      row.append(textWrap);
      const actions=document.createElement('div');
      actions.className='queued-item-actions';
      const isBusy=entry.pendingSend||busyId===entry.request_id;
      const sendNowBtn=document.createElement('button');
      sendNowBtn.type='button';
      sendNowBtn.className='queued-act-btn is-send';
      sendNowBtn.dataset.queuedAct='send-now';
      sendNowBtn.setAttribute('aria-label','立即发送');
      sendNowBtn.title='立即发送（中断当前轮并立刻执行这条）';
      sendNowBtn.innerHTML=QUEUED_SEND_SVG;
      sendNowBtn.disabled=isBusy;
      sendNowBtn.addEventListener('click',()=>sendQueuedMessageNow(entry.request_id));
      const editBtn=document.createElement('button');
      editBtn.type='button';
      editBtn.className='queued-act-btn is-edit';
      editBtn.dataset.queuedAct='edit';
      editBtn.setAttribute('aria-label','编辑排队消息');
      editBtn.title='编辑';
      editBtn.innerHTML=QUEUED_EDIT_SVG;
      editBtn.disabled=isBusy;
      editBtn.addEventListener('click',()=>{
        queuedEditingId=entry.request_id;
        queuedEditDraft=entry.text||'';
        renderQueuedPanel(task);
      });
      const delBtn=document.createElement('button');
      delBtn.type='button';
      delBtn.className='queued-act-btn is-del';
      delBtn.dataset.queuedAct='delete';
      delBtn.setAttribute('aria-label','删除排队消息');
      delBtn.title='删除';
      delBtn.innerHTML=QUEUED_DEL_SVG;
      delBtn.disabled=isBusy;
      delBtn.addEventListener('click',()=>deleteQueuedMessage(entry.request_id));
      actions.append(sendNowBtn,editBtn,delBtn);
      row.append(actions);
    }
    return row;
  });
  listEl.replaceChildren(...rows);
  return true;
}

function applyQueuedActionResponse(id,data){
  if(selected!==id||!data||typeof data!=='object')return;
  if('followup' in data)followup=data.followup||null;
  if(typeof queuedMessages!=='undefined'&&Array.isArray(data.queued_messages))queuedMessages=data.queued_messages;
  if(Array.isArray(data.outbox)&&typeof reconcileOutbox==='function')reconcileOutbox(id,data.outbox);
}

async function deleteQueuedMessage(reqId){
  const id=selected;
  if(!id||!reqId||(typeof queuedBusyId!=='undefined'&&queuedBusyId))return;
  if(typeof queuedBusyId!=='undefined')queuedBusyId=reqId;
  showTask();
  try{
    const response=await fetch('/api/sessions/'+id+'/followup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({cancel:true,request_id:reqId})});
    const data=await readJson(response);
    if(!response.ok)throw Error(data.error||'删除失败');
    if(typeof queuedEditingId!=='undefined'&&queuedEditingId===reqId){queuedEditingId=null;queuedEditDraft=''}
    applyQueuedActionResponse(id,data);
    if(typeof optimisticItems==='function'){
      const opt=optimisticItems(id);
      const idx=opt.findIndex(x=>x.requestId===reqId);
      if(idx>=0){
        for(const photo of opt[idx].photos||[])if(typeof URL!=='undefined'&&URL.revokeObjectURL)URL.revokeObjectURL(photo.url);
        opt.splice(idx,1);
      }
    }
    if(typeof renderConversation==='function')renderConversation();
  }catch(e){
    if(selected===id)followup={...(followup||{}),notice:e.message};
  }finally{
    if(typeof queuedBusyId!=='undefined')queuedBusyId=null;
    if(selected===id)showTask();
  }
}

async function saveEditedQueuedMessage(reqId,nextText){
  const id=selected;
  if(!id||!reqId||(typeof queuedBusyId!=='undefined'&&queuedBusyId))return;
  const cleaned=String(nextText||'').trim();
  const current=typeof tasks!=='undefined'&&Array.isArray(tasks)?tasks.find(x=>x.session_id===id):null;
  const entry=currentQueuedItems(current).find(x=>x.request_id===reqId);
  if(!cleaned&&!(entry?.images?.length||entry?.localPhotos?.length)){
    if(selected===id){followup={...(followup||{}),notice:'排队消息内容不能为空'};showTask()}
    return;
  }
  if(typeof queuedBusyId!=='undefined')queuedBusyId=reqId;
  showTask();
  try{
    const response=await fetch('/api/sessions/'+id+'/followup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({edit_queued:reqId,prompt:cleaned})});
    const data=await readJson(response);
    if(!response.ok)throw Error(data.error||'保存失败');
    if(typeof queuedEditingId!=='undefined')queuedEditingId=null;
    queuedEditDraft='';
    applyQueuedActionResponse(id,data);
    if(typeof optimisticItems==='function'){
      const opt=optimisticItems(id).find(x=>x.requestId===reqId);
      if(opt)opt.text=cleaned;
    }
  }catch(e){
    if(selected===id)followup={...(followup||{}),notice:e.message};
  }finally{
    if(typeof queuedBusyId!=='undefined')queuedBusyId=null;
    if(selected===id)showTask();
  }
}

async function sendQueuedMessageNow(reqId){
  const id=selected;
  if(!id||!reqId||(typeof queuedBusyId!=='undefined'&&queuedBusyId))return;
  if(typeof queuedBusyId!=='undefined')queuedBusyId=reqId;
  showTask();
  let needInterrupt=false;
  try{
    const response=await fetch('/api/sessions/'+id+'/followup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({send_now:reqId})});
    const data=await readJson(response);
    if(!response.ok)throw Error(data.error||'插队发送失败');
    if(typeof queuedEditingId!=='undefined'&&queuedEditingId===reqId){queuedEditingId=null;queuedEditDraft=''}
    applyQueuedActionResponse(id,data);
    needInterrupt=!!data.need_interrupt;
    if(typeof renderConversation==='function')renderConversation();
  }catch(e){
    if(selected===id)followup={...(followup||{}),notice:e.message};
  }finally{
    if(typeof queuedBusyId!=='undefined')queuedBusyId=null;
    if(selected===id)showTask();
  }
  if(needInterrupt&&selected===id){
    const current=typeof tasks!=='undefined'&&Array.isArray(tasks)?tasks.find(x=>x.session_id===id):null;
    if((current?.stop_stalled||current?.stop_requested)&&typeof forceStopCurrent==='function'){
      await forceStopCurrent();
    }else if(typeof interruptCurrent==='function'){
      await interruptCurrent();
    }
  }
}

function renderClaudeComposer(task,action){
  const provider=task?.provider||'codex',hostLabel=provider==='antigravity'?'Antigravity':provider==='claude'?'Claude':'Codex';
  const agyApp=provider==='antigravity'&&!antigravityUsesCli();
  const hasQueuedPanel=!!(typeof $==='function'&&$('queued-panel'));
  const queuedCount=hasQueuedPanel?currentQueuedItems(task).length:0;
  const hasActiveQuestion=typeof questionGroups!=='undefined'&&Array.isArray(questionGroups)&&questionGroups.some(g=>!(g?.desktop_only===true&&g?.can_continue_from_board!==true));
  const waiting=followup?.status==='waiting_session',relayWaiting=followup?.status==='waiting_relay',cliActive=['starting','running','needs_approval','waiting_relay'].includes(followup?.status);
  const confirmPending=!!followup?.confirmation_pending;
  const needsApproval=followup?.status==='needs_approval';
  const canQueueWhileBusy=(hasQueuedPanel||hasActiveQuestion)&&!confirmPending&&!needsApproval;
  $('prompt').disabled=!task;
  $('photo-picker').disabled=!task;
  const typed=!!String($('prompt').value||'').trim()||(typeof pendingPhotos!=='undefined'&&pendingPhotos.length>0),stopping=!!task?.stop_requested;
  const runningNow=cliActive||task?.status==='running'||task?.team?.status==='running';
  const allowQueueSend=canQueueWhileBusy&&typed&&(runningNow||waiting||hasActiveQuestion);
  const showLegacyCancel=waiting&&!hasQueuedPanel&&!allowQueueSend;
  const stoppable=!allowQueueSend&&!showLegacyCancel&&(cliActive||(runningNow&&!typed));
  const canForceStop=stoppable&&stopping&&!!task?.stop_stalled&&!interruptBusy;
  const showBusyLabel=busy&&(typeof busySlow==='undefined'||busySlow);
  const blocked=busy||!task||confirmPending||(!allowQueueSend&&(cliActive||needsApproval));
  action.dataset.mode=showLegacyCancel?'cancel':canForceStop?'force-stop':stoppable?'interrupt':'send';
  action.classList.toggle('stop-mode',showLegacyCancel||stoppable);
  action.disabled=busy||(canForceStop?false:stoppable?(interruptBusy||stopping):(blocked&&!showLegacyCancel));
  action.textContent=showBusyLabel?'发送中…':showLegacyCancel?'取消排队':canForceStop?'强制结束':stoppable?(interruptBusy||stopping?'正在停止…':'停止'):'发送';
  action.title=canForceStop?'桌面端当前步骤耗时过长或被弹窗阻塞，点击立即在看板结束本轮':stoppable?(hasActiveQuestion?'停止当前 '+hostLabel+' 任务；不想选选项时，也可直接在下方输入追问并发送':'停止当前 '+hostLabel+' 任务；输入内容后可直接排队下一条追问'):'';
  if(task?.team?.enabled){
    $('prompt').placeholder=queuedCount>0?'继续输入可追加下一条排队消息…':confirmPending?'请先确认上方需求，可先写好下一条…':hasActiveQuestion?'可回答上方问题，也可以输入追问…':runningNow?'协同执行中，发送将自动排队…':'输入消息，继续追问…';
  }else if(agyApp){
    $('prompt').placeholder=hasActiveQuestion?'不想选？可直接输入追问，发送后将自动跳过选项继续…':queuedCount>0?'继续输入可追加下一条排队消息…':waiting?'已排队，本轮结束后自动继续，可先写下一条…':relayWaiting?'正在连接桌面端桥接，发送将自动排队…':cliActive?'执行中，发送将自动排队…':confirmPending&&task?'请先确认上方需求，可先写好下一条…':runningNow?'执行中，发送将自动排队…':'输入消息，直接在 Antigravity 桌面端原会话继续…';
  }else{
    $('prompt').placeholder=hasActiveQuestion?'不想选？可直接输入追问，发送后将自动跳过选项继续…':queuedCount>0?'继续输入可追加下一条排队消息…':waiting?'已排队，本轮结束后自动执行，可先写下一条…':cliActive?'执行中，发送将自动排队…':confirmPending&&task?'请先确认上方需求，可先写好下一条…':runningNow?'执行中，发送将自动排队…':'输入消息，继续追问…';
  }
}

async function cancelQueued(){
  const id=selected;
  if(!id||busy)return;
  busy=true;
  showTask();
  try{
    const response=await fetch('/api/sessions/'+id+'/followup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({cancel:true})});
    const data=await readJson(response);
    if(!response.ok)throw Error(data.error||'取消失败')
  }catch(e){followup={...followup,notice:e.message}}finally{busy=false;await refreshFollowup();showTask()}
}

function renderShareGuestComposer(task){
  if(typeof renderTeamGateRulingBar==='function')renderTeamGateRulingBar(null);
  const info=typeof shareGuestInfo==='function'?shareGuestInfo():null;
  const viewOnly=!info||info.mode!=='chat';
  const card=$('composer-card'),ro=$('share-readonly-footer'),note=typeof document!=='undefined'&&typeof document.querySelector==='function'?document.querySelector('.compose-note'):null;
  if($('open-app'))$('open-app').hidden=true;
  if($('copy-screen'))$('copy-screen').hidden=true;
  if($('settings-panel'))$('settings-panel').hidden=true;
  if($('settings-toggle'))$('settings-toggle').hidden=true;
  if($('permission-control'))$('permission-control').hidden=true;
  if($('permission-panel'))$('permission-panel').hidden=true;
  if($('permission-readonly-note'))$('permission-readonly-note').hidden=true;
  if($('approval'))$('approval').hidden=true;
  if($('confirmation-review'))$('confirmation-review').hidden=true;
  if($('queued-panel')){$('queued-panel').hidden=true;$('queued-panel').dataset.sig=''}
  $('detail-id').replaceChildren(hostIcon(task?.provider),document.createTextNode(providerName(task?.provider)));
  if(ro)ro.hidden=!viewOnly;
  if(card)card.hidden=viewOnly;
  if(note)note.hidden=viewOnly;
  if(viewOnly){
    syncRetryTurnButton(null);
    syncQuestionReopenButton(null);
    return;
  }
  const activeFollowup=isStaleFollowup(task,followup)?null:followup;
  const waiting=['waiting_relay','waiting_session'].includes(activeFollowup?.status);
  const running=task?.status==='running'||['starting','running','needs_approval'].includes(activeFollowup?.status);
  const polText=info.tool_policy==='trusted'?'协作模式':info.tool_policy==='owner_approval'?'敏感操作需机主审批':'只读问答';
  $('relay-state').textContent='访客对话 · '+polText;
  $('relay-state').className='relay-state connected';
  $('relay-state').title='通过端到端加密共享链接在当前会话中协作对话';
  $('channel-dot')?.classList?.toggle?.('disconnected',false);
  const state=$('followup-state');
  const isErr=activeFollowup?.status==='failed'&&!activeFollowup?.stopped;
  state.className='followup-state';
  state.classList.toggle('error',isErr);
  if(Number(task?.pending_approvals)>0){
    state.textContent='模型请求执行敏感操作，正在等待机主审批后继续…';
  }else if(isErr){
    state.textContent='上次发送失败：'+(activeFollowup.error||'请稍后重试');
  }else if(waiting){
    state.textContent='追问已排队，当前轮结束后自动执行…';
  }else if(running){
    state.textContent='模型正在回复中，请稍候…';
  }else if(questionGroups.length){
    state.textContent='模型正在等待回答，请在上方问题卡片中选择或填写。';
  }else{
    state.textContent='';
  }
  const nick=info.guest_name||'访客';
  $('prompt').disabled=!task;
  $('photo-picker').disabled=!task;
  $('prompt').placeholder=running?'模型正在回复中，可先写好下一条消息…':'以「'+nick+'」身份向模型提问…';
  const action=$('send');
  action.dataset.mode='send';
  action.classList.remove('stop-mode');
  action.disabled=busy||!task||waiting||['starting','running','needs_approval'].includes(activeFollowup?.status);
  action.textContent=(busy&&(typeof busySlow==='undefined'||busySlow))?'发送中…':'发送';
  action.title='';
  const preview=$('quote-preview');
  preview.hidden=!quote;
  $('quote-preview-text').textContent=quote?((quote.role==='user'?'使用者':providerName(task?.provider))+'：'+quote.text):'';
  syncRetryTurnButton(task);
  syncQuestionReopenButton(task);
}

function renderComposer(task){
  if(typeof isShareGuest==='function'&&isShareGuest()){
    renderShareGuestComposer(task);
    return;
  }
  if($('share-readonly-footer'))$('share-readonly-footer').hidden=true;
  if($('composer-card'))$('composer-card').hidden=false;
  const composeNoteEl=typeof document!=='undefined'&&typeof document.querySelector==='function'?document.querySelector('.compose-note'):null;
  if(composeNoteEl)composeNoteEl.hidden=false;
  if(typeof renderTeamGateRulingBar==='function')renderTeamGateRulingBar(draft&&!selected?null:task);
  if(draft&&!selected){renderDraftComposer();return}
  const trae=task?.provider==='trae',claude=task?.provider==='claude',agy=task?.provider==='antigravity',isTeam=!!task?.team?.enabled;
  if(typeof renderTeamMentionBar==='function')renderTeamMentionBar(task);
  const appLink=claude?claudeAppLink(task):'';
  $('open-app').hidden=isTeam||trae||agy||(claude&&!appLink);
  $('open-app').textContent=claude?'在 Claude 中打开 ↗':'在 Codex 中打开 ↗';
  if(claude&&appLink)$('open-app').href=appLink;
  const resumeCmd=localBoard()?(task?.resume_command||''):'';
  const copyScreenBtn=$('copy-screen');
  copyScreenBtn.hidden=isTeam||!resumeCmd;
  if(resumeCmd){
    copyScreenBtn.dataset.cmd=resumeCmd;
    copyScreenBtn.title='复制本机终端续写命令：'+resumeCmd
  }
  $('detail-id').replaceChildren(hostIcon(isTeam?'team':task?.provider),document.createTextNode(isTeam?(task.team.name||'多 Agent 协同'):providerName(task?.provider)));
  if(trae){chosenModel='';chosenEffort=''}
  const cliRunning=['starting','running','needs_approval'].includes(followup?.status);
  const running=task?.status==='running'||task?.team?.status==='running'||cliRunning;
  const waiting=['waiting_relay','waiting_session'].includes(followup?.status);
  // Model/effort apply per turn, so they stay adjustable while a turn runs or is queued; the pick takes effect on the next message.
  const settingsLocked=busy||!task||!!followup?.confirmation_pending;
  const settingsHint=running||waiting?'（本轮执行中，调整将用于下一条消息）':'';
  $('prompt').disabled=!task;
  $('photo-picker').disabled=!task;
  const action=$('send');
  const state=$('followup-state');
  const activeFollowup=isStaleFollowup(task,followup)?null:followup;
  const isFollowupError=activeFollowup?.status==='failed'&&!activeFollowup?.stopped;
  if(task?.status==='completed'&&!running&&(interruptNotice.startsWith('已请求停止')||interruptNotice.startsWith('已取消停止')))interruptNotice='';
  const stopNotice=interruptNotice;
  $('confirmation-review').hidden=!followup?.confirmation_pending;
  $('confirmation-review-text').textContent='请先查看上方 '+providerName(task?.provider)+' 对需求的复述。确认后才会执行原任务。';
  const hasUnifiedApprovals=typeof Tatai!=='undefined'&&!!Tatai.approvals?.hasPendingTickets?.(selected);
  $('approval').hidden=followup?.status!=='needs_approval'||hasUnifiedApprovals;
  $('approval-detail').textContent=followup?.approval?.detail||(providerName(task?.provider)+' 请求批准下一步操作');
  const attempt=currentApprovalAttempt();
  $('approve').disabled=$('decline').disabled=!!attempt?.busy;
  $('approve').textContent=attempt?.busy==='accept'?'提交中…':'批准一次';
  $('decline').textContent=attempt?.busy==='decline'?'提交中…':'拒绝';
  $('approval-error').hidden=!attempt?.error;
  $('approval-error').textContent=attempt?.error||'';
  $('approve').title='';
  renderSettings(task);
  renderAntigravityTransportControl(agy&&!isTeam);
  if(isTeam){
    $('settings-panel').hidden=true;
    $('settings-toggle').hidden=true;
    $('relay-state').textContent='协同编队 · '+((task.team.hosts||[]).map(h=>providerName(h)).join(' + ')||'就绪');
    $('relay-state').title='多 Agent 跨宿主协同就绪：点击右上角「协同编队」可随时增删角色或切换模型';
    $('relay-state').className='relay-state connected';
    $('channel-dot')?.classList?.toggle?.('disconnected',false);
    state.className='followup-state';
    state.classList.toggle('error',task.team.status==='failed'||!!task.team.last_error||isFollowupError);
    state.textContent=stopNotice||(isFollowupError?(activeFollowup.error||activeFollowup.notice):'')||(typeof teamStateSummaryText==='function'?teamStateSummaryText(task):'');
    renderClaudeComposer(task,action);
  }else if(trae){
    const active=busy||!task||task.status!=='completed'||running||waiting||!!followup?.confirmation_pending;
    action.dataset.mode=running?'interrupt':'send';
    action.classList.toggle('stop-mode',running);
    action.disabled=running?(busy||interruptBusy):true;
    action.textContent=running?(interruptBusy?'正在停止…':'停止'):'发送';
    action.title=running?'将看板上的 TRAE 会话状态重置为已结束（如 TRAE 客户端内仍在运行，请在 TRAE 内同步停止）':'';
    $('prompt').placeholder=running?'任务正在执行，可点击右侧「停止」重置看板状态…':'输入消息，继续追问…';
    $('model-select').disabled=true;
    $('effort-select').disabled=true;
    $('model-select').title=$('effort-select').title='';
    $('settings-panel').hidden=true;
    $('settings-toggle').hidden=true;
    $('settings-toggle').disabled=false;
    $('relay-state').textContent='TRAE：通过原对话 Hook 接入';
    $('relay-state').title='在 TRAE 原对话中执行追问；停止与模型切换请在 TRAE 内操作';
    $('relay-state').className='relay-state connected';
    $('channel-dot')?.classList?.toggle?.('disconnected',false);
    state.className='followup-state';
    state.classList.toggle('error',isFollowupError);
    if(running)state.textContent='在 TRAE 原对话中执行追问；任务正在运行，停止、批准与模型切换请在 TRAE 内操作。';
    else if(activeFollowup?.status==='waiting_session')state.textContent='请求已登记，等待绑定的 TRAE 原对话领取；停止与模型切换请在 TRAE 内操作。';
    else state.textContent='在 TRAE 原对话中执行追问；停止与模型切换请在 TRAE 内操作。';
  }else if(claude||agy){
    const hostLabel=agy?'Antigravity':'Claude';
    if(agy&&!antigravityUsesCli()){
      const connected=antigravitySidecarConnected();
      $('settings-toggle').hidden=false;
      $('settings-toggle').disabled=false;
      $('settings-toggle').title='当前为 App 原会话直连模式（沿用桌面端模型）；点击可切换为本机 Turbo CLI';
      $('model-select').disabled=true;
      $('effort-select').disabled=true;
      $('model-select').title=$('effort-select').title='App 原会话直连模式沿用桌面端当前模型；切换为 Turbo CLI 后可按轮选择模型';
      $('relay-state').textContent=connected?'Antigravity · App 原会话直连就绪':'Antigravity · 需在 App 启用桥接';
      $('relay-state').title=connected?'追问与新建任务直接在 Antigravity 桌面端原会话执行，沿用桌面端账号与订阅额度':'请打开 Antigravity 桌面端，在左侧 Automations 面板启用「'+antigravitySidecarTitle()+'」';
      $('relay-state').className='relay-state '+(connected?'connected':'disconnected');
      $('channel-dot')?.classList?.toggle?.('disconnected',!connected);
    }else{
      $('settings-toggle').hidden=false;
      $('settings-toggle').disabled=settingsLocked;
      $('settings-toggle').title='选择 CLI 追问使用的模型和思考深度，后续轮次自动沿用（Turbo 自动放行）'+settingsHint;
      $('model-select').disabled=settingsLocked;
      $('effort-select').disabled=settingsLocked;
      $('model-select').title=$('effort-select').title='';
      $('relay-state').textContent=hostLabel+' · Turbo CLI 就绪';
      $('relay-state').title='看板追问直接通过本机 CLI（Turbo 免审批模式）执行并合并到当前会话；回到桌面端继续提问时自动同步进展';
      $('relay-state').className='relay-state connected';
      $('channel-dot')?.classList?.toggle?.('disconnected',false);
    }
    state.className='followup-state';
    const isStopErr=stopNotice.startsWith('停止失败')||stopNotice.startsWith('取消停止失败')||stopNotice.startsWith('强制结束失败');
    const isHostErr=retryableTurnError(task)?.source==='host_error';
    state.classList.toggle('error',isFollowupError||isStopErr||isHostErr);
    const hostStop=task?.stop_requested?(task?.stop_stalled?('已预约在当前步骤结束后停止；'+hostLabel+' 桌面端当前步骤耗时较长或被弹窗阻塞，可点击右侧「强制结束」立即在看板结束本轮。'):('已请求停止：'+hostLabel+' 桌面会话做完当前这一步就会停下。')):stopNotice||'';
    state.textContent=hostStop||(agy?antigravityStateText(task):claudeStateText(task));
    renderClaudeComposer(task,action);
  }else{
    $('settings-toggle').hidden=false;
    $('settings-toggle').disabled=settingsLocked||!modelCatalog.length;
    $('settings-toggle').title='选择 Codex 追问使用的模型和思考深度（Turbo 自动放行）'+settingsHint;
    $('model-select').disabled=settingsLocked||!modelCatalog.length;
    $('effort-select').disabled=settingsLocked||!modelCatalog.length;
    $('model-select').title=$('effort-select').title='';
    $('relay-state').textContent='Codex · Turbo CLI 就绪';
    $('relay-state').title='看板追问直接通过本机 Codex App Server（Turbo 免审批模式）执行；若桌面端正占用会话则自动无感分叉并合并展示';
    $('relay-state').className='relay-state connected';
    $('channel-dot')?.classList?.toggle?.('disconnected',false);
    state.className='followup-state';
    const codexHostErr=retryableTurnError(task);
    const isCodexHostErr=codexHostErr?.source==='host_error';
    state.classList.toggle('error',isFollowupError||stopNotice.startsWith('停止失败')||isCodexHostErr);
    state.textContent=stopNotice||(
      Number(task?.pending_approvals)>0?uiText('approvals.waitingInBoard','{host} 正在等待你在上方审批卡中处理。',{host:'Codex'}):waiting?(activeFollowup?.notice||activeFollowup?.error||'已排队：Codex 当前这一轮结束时立即通过 App Server 自动接力执行。'):activeFollowup?.status==='failed'?((activeFollowup.stopped?'上次追问：':'上次追问失败：')+(activeFollowup.error||'未知错误')):['starting','running'].includes(activeFollowup?.status)?'追问正在通过本机 Codex App Server 执行，回复会自动显示在上方。':questionGroups.length?((typeof isQuestionDismissed==='function'&&isQuestionDismissed())?'已收起待回答问题卡片，可点击右侧重新展开作答。':'Codex 正在等待回答，请在问题框中选择或填写。'):task?.status==='running'?'':isCodexHostErr?('执行异常中断：'+codexHostErr.error):activeFollowup?.notice||'');
    renderClaudeComposer(task,action);
  }
  const allDesktopOnly=questionGroups.length>0&&questionGroups.every(g=>g?.desktop_only===true&&g?.can_continue_from_board!==true);
  const questionTitleHost=allDesktopOnly?(questionGroups[0]?.kind==='antigravity'?'Antigravity':questionGroups[0]?.kind==='claude'?'Claude App':'App'):providerName(task?.provider);
  $('question-title').textContent=questionTitleHost+(allDesktopOnly?' 正在桌面端等待你的回答':' 正在等待你的回答');
  const confirmation=confirmationBySession.get(selected);
  $('confirm-before').checked=!!confirmation?.enabled;
  $('confirm-before').disabled=!task||!!confirmation?.loading;
  const preview=$('quote-preview');
  preview.hidden=!quote;
  $('quote-preview-text').textContent=quote?((quote.role==='user'?'使用者':providerName(task?.provider))+'：'+quote.text):'';
  if(typeof Tatai!=='undefined'&&Tatai.approvals&&typeof Tatai.approvals.renderPermissionForTask==='function')Tatai.approvals.renderPermissionForTask(task,{antigravityUsesCli:antigravityUsesCli()});
  const queuedShown=renderQueuedPanel(task);
  if(queuedShown&&state&&typeof state.textContent==='string'&&state.textContent.startsWith('已排队')){
    state.textContent='';
  }
  syncRetryTurnButton(task);
  syncQuestionReopenButton(task);
  syncSettingChips();
}

async function interruptCurrent(){
  const id=selected,current=tasks.find(x=>x.session_id===id),turnId=current?.turn_id;
  if(!id||interruptBusy||busy)return;
  if(!turnId&&!current?.team?.enabled&&!hookQueuedProvider(current?.provider)&&!['starting','running'].includes(followup?.status)){interruptNotice='请刷新看板，获取当前运行轮次后再停止。';showTask();return}
  interruptBusy=true;
  interruptNotice='';
  showTask();
  try{
    const response=await fetch('/api/sessions/'+id+'/interrupt',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({turn_id:turnId})});
    const data=await readJson(response);
    if(!response.ok)throw Error(data.error||'停止失败');
    if(selected===id)interruptNotice=data.notice||'已请求停止，等待任务停下。';
    await refresh()
  }catch(e){if(selected===id)interruptNotice='停止失败：'+e.message}finally{interruptBusy=false;if(selected===id)showTask()}
}

async function cancelStopRequest(){
  const id=selected;
  if(!id||interruptBusy||busy)return;
  interruptBusy=true;
  interruptNotice='';
  showTask();
  try{
    const response=await fetch('/api/sessions/'+id+'/interrupt',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({cancel:true})});
    const data=await readJson(response);
    if(!response.ok)throw Error(data.error||'取消停止失败');
    if(selected===id)interruptNotice=data.notice||'';
    await refresh()
  }catch(e){if(selected===id)interruptNotice='取消停止失败：'+e.message}finally{interruptBusy=false;if(selected===id)showTask()}
}

async function forceStopCurrent(){
  const id=selected,current=tasks.find(x=>x.session_id===id),turnId=current?.turn_id;
  if(!id||interruptBusy||busy)return;
  interruptBusy=true;
  interruptNotice='';
  showTask();
  try{
    const response=await fetch('/api/sessions/'+id+'/interrupt',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({turn_id:turnId,force:true})});
    const data=await readJson(response);
    if(!response.ok)throw Error(data.error||'强制结束失败');
    if(selected===id)interruptNotice=data.notice||'已在看板结束当前轮次；可直接在下方发送新消息继续。';
    await refresh()
  }catch(e){if(selected===id)interruptNotice='停止失败：'+e.message}finally{interruptBusy=false;if(selected===id)showTask()}
}
