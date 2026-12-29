// Video cards load only a small poster. Original bytes are fetched by the lightbox on demand.
function videoAttachmentNode(media){
  const link=document.createElement('a');
  link.className='attachment attachment-video';link.href=media.url;
  link.dataset.mediaKind='video';link.dataset.mediaSrc=media.url;link.dataset.mediaAlt=media.alt||'视频';
  if(media.poster_url)link.dataset.posterUrl=media.poster_url;
  link.setAttribute('aria-label','播放视频 '+(media.alt||''));
  const cover=document.createElement('div');cover.className='attachment-video-cover';
  if(media.poster_url){
    const poster=document.createElement('img');poster.alt='';poster.decoding='async';poster.loading='lazy';
    attachManagedImage(poster,link,media.poster_url);cover.append(poster)
  }
  const play=document.createElement('span');play.className='attachment-video-play';play.textContent='▶';
  play.setAttribute('aria-hidden','true');cover.append(play);
  const badges=document.createElement('span');badges.className='attachment-video-badges';
  const labels=[];
  if(media.duration)labels.push(typeof mediaDurationLabel==='function'?mediaDurationLabel(media.duration):Math.round(media.duration)+'s');
  if(media.size>0)labels.push(media.size>=1024*1024?(media.size/1024/1024).toFixed(1)+' MB':
    media.size>=1024?Math.ceil(media.size/1024)+' KB':media.size+' B');
  badges.textContent=labels.join(' · ')||'视频';cover.append(badges);
  const caption=document.createElement('span');caption.className='attachment-video-caption';caption.textContent=media.alt||'视频';
  link.append(cover,caption);return link
}

function isVideoAttachment(media){
  return media?.kind==='video'||/\.(?:mp4|mov|webm|m4v)(?:[?#]|$)/i.test(media?.url||'')
}

// Message bubbles, unified tool-step lists, collapsible long outputs, and copy/quote buttons.

const CODE_FOLD_LINES=28,PROCESS_FOLD_LINES=28,TOOL_STEPS_PREVIEW=4;
const foldExpandedByKey=new Map();
const TOOL_KIND_FALLBACKS={command:'命令',read:'读取',edit:'编辑',search:'搜索',web:'网页',agent:'代理',question:'提问',tool:'工具'};
const teamEventCardKinds=new Set(['handoff','checkpoint','plan','gate','mode_divider','async_review_alert','stage_duration_notice']);
const questionToolNames=new Set(['ask_question','askuserquestion','request_user_input','request_user_input_async']);

function readFoldExpanded(key){
  return key&&foldExpandedByKey.has(key)?foldExpandedByKey.get(key):undefined
}

function writeFoldExpanded(key,expanded){
  if(!key)return;
  if(foldExpandedByKey.has(key))foldExpandedByKey.delete(key);
  foldExpandedByKey.set(key,!!expanded);
  while(foldExpandedByKey.size>500){
    const oldest=foldExpandedByKey.keys().next().value;
    foldExpandedByKey.delete(oldest)
  }
}

function countTextLines(text){
  const raw=String(text||'');
  if(!raw)return 0;
  return raw.replace(/\r?\n$/,'').split(/\r?\n/).length
}

function formatFileUri(uri){
  const m=/^file:\/\/(?:localhost)?(\/[^#?\s]*|~(?:\/[^#?\s]*)?)(?:#L(\d+)(?:-L?(\d+))?)?$/i.exec(uri||'');
  if(!m)return null;
  let p=m[1];
  try{p=decodeURIComponent(p)}catch{}
  return p+(m[2]?':'+m[2]+(m[3]?'-'+m[3]:''):'')
}

let remoteLazyImageObserver=null;
const remoteLazyImageCallbacks=typeof WeakMap==='function'?new WeakMap():null;

function isRemoteImageTransport(){
  return typeof Tatai!=='undefined'&&(Tatai.net?.transport?.name==='relay'||Boolean(Tatai.net?.isRelay)||Boolean(Tatai.computers?.isActiveRemote?.()))
}

function observeRemoteLazyImage(img,trigger){
  if(!img||typeof trigger!=='function'||!remoteLazyImageCallbacks||typeof globalThis.IntersectionObserver!=='function'){
    trigger();
    return false
  }
  if(!remoteLazyImageObserver){
    remoteLazyImageObserver=new globalThis.IntersectionObserver(entries=>{
      for(const entry of entries){
        if(!entry.isIntersecting&&entry.intersectionRatio<=0)continue;
        const target=entry.target;
        const cb=remoteLazyImageCallbacks.get(target);
        remoteLazyImageCallbacks.delete(target);
        try{remoteLazyImageObserver.unobserve(target)}catch{}
        if(cb)cb()
      }
    },{rootMargin:'400px 0px'});
  }
  remoteLazyImageCallbacks.set(img,trigger);
  try{
    remoteLazyImageObserver.observe(img);
    return true
  }catch{
    remoteLazyImageCallbacks.delete(img);
    trigger();
    return false
  }
}

function attachManagedImage(img,container,rawPath,opts={}){
  if(!img||!rawPath)return null;
  let syncDone=false,settled=false,slot=container||null;
  const resolveContainer=()=>{
    if(!slot&&typeof opts.ensureContainer==='function')slot=opts.ensureContainer()||null;
    return slot
  };
  const setLoading=on=>{
    const host=on?resolveContainer():slot;
    if(on){
      host?.classList?.remove?.('is-img-error');
      host?.classList?.add?.('is-img-loading');
      if(img.dataset)img.dataset.imgPending='1'
    }else{
      host?.classList?.remove?.('is-img-loading');
      if(img.dataset)delete img.dataset.imgPending
    }
  };
  const cleanup=()=>{
    img.removeEventListener?.('load',onLoad);
    img.removeEventListener?.('error',onError)
  };
  const finishLoad=()=>{
    if(settled)return;
    settled=true;
    cleanup();
    setLoading(false);
    slot?.classList?.remove?.('is-img-error');
    opts.onLoad?.()
  };
  const finishError=()=>{
    if(settled)return;
    settled=true;
    cleanup();
    setLoading(false);
    if(opts.onError)opts.onError();
    else resolveContainer()?.classList?.add?.('is-img-error')
  };
  let retriedSeeded=false;
  function onLoad(){
    const cur=img.currentSrc||img.getAttribute?.('src')||img.src||'';
    if(img.naturalWidth===0&&/^blob:/i.test(cur)){finishError();return}
    finishLoad()
  }
  function onError(){
    if(!retriedSeeded&&typeof Tatai!=='undefined'&&Tatai.net?.isSeededImage?.(rawPath)){
      retriedSeeded=true;
      Tatai.net.evictImage?.(rawPath);
      setLoading(true);
      const retryReq=Tatai.net.image(rawPath,applyUrl);
      if(retryReq&&typeof retryReq.then==='function'){
        retryReq.then(url=>{if(!url)finishError()}).catch(()=>{finishError()})
      }
      return
    }
    finishError()
  }
  img.addEventListener?.('load',onLoad);
  img.addEventListener?.('error',onError);
  let instantCached=false,syncLocalUrl=false;
  const applyUrl=url=>{
    if(settled)return;
    if(!url){finishError();return}
    if(opts.onUrl&&opts.onUrl(url)===false){settled=true;cleanup();return}
    const isLocalUrl=/^(?:blob|data):/i.test(url);
    if(isLocalUrl){
      if(!syncDone)syncLocalUrl=true;
      if(img.loading==='lazy'){
        img.loading='eager';
        img.removeAttribute?.('loading')
      }
    }
    if(opts.useAttr)img.setAttribute?.('src',url);
    else img.src=url;
    if(!syncDone&&isLocalUrl&&img.complete&&img.naturalWidth>0){
      instantCached=true;
      finishLoad();
      return
    }
    if(img.complete&&img.naturalWidth>0)finishLoad()
  };
  const startImageFetch=()=>{
    if(settled)return null;
    const req=Tatai.net.image(rawPath,applyUrl);
    if(req&&typeof req.then==='function'){
      req.then(url=>{if(!url)finishError()}).catch(()=>{finishError()})
    }
    return req
  };
  const cachedSync=typeof Tatai!=='undefined'&&typeof Tatai.net?.peekImage==='function'?Tatai.net.peekImage(rawPath):null;
  const deferRemoteLazy=!cachedSync&&opts.lazy!==false&&isRemoteImageTransport()&&typeof globalThis.IntersectionObserver==='function';
  let req=null;
  if(deferRemoteLazy){
    setLoading(true);
    req=new Promise(resolve=>{
      observeRemoteLazyImage(img,()=>{
        if(settled){resolve(null);return}
        const started=startImageFetch();
        if(started&&typeof started.then==='function')started.then(resolve,()=>resolve(null));
        else resolve(started)
      })
    });
    syncDone=true;
  }else{
    req=startImageFetch();
    syncDone=true;
    if(opts.lazy!==false&&!/^(?:blob|data):/i.test(img.getAttribute?.('src')||img.src||''))img.loading='lazy';
    if(!settled&&!instantCached){
      if(img.complete&&img.naturalWidth>0)finishLoad();
      else if(!syncLocalUrl)setLoading(true)
    }
  }
  return req
}

function setQuote(item){
  quote={text:item.text||'',role:item.role,timestamp:item.timestamp||null,phase:item.phase||null};
  showTask();
  $('prompt').focus();
  $('prompt').scrollIntoView({block:'nearest'})
}

function formatToolStepsCopy(steps){
  return (steps||[]).map(s=>s.name+(s.summary?': '+s.summary:'')+(s.count>1?' ×'+s.count:'')).join('\n')
}

function copyButton(item){
  const button=document.createElement('button');
  button.className='quote-button copy-button';
  button.type='button';
  button.textContent=uiText('conversation.copyMessage','复制');
  button.title=uiText('conversation.copyMessageTitle','复制这条消息的文字');
  button.setAttribute('aria-label',uiText('conversation.copyMessageAria','复制这条消息'));
  const copyValue=item.text||formatToolStepsCopy(item.tool_steps);
  button.addEventListener('click',async event=>{
    event.preventDefault();
    event.stopPropagation();
    const ok=await copyText(copyValue||'');
    button.textContent=ok?uiText('common.copied','已复制'):uiText('common.copyFailed','复制失败');
    clearTimeout(button.resetTimer);
    button.resetTimer=setTimeout(()=>{button.textContent=uiText('conversation.copyMessage','复制')},1500)
  });
  button.hidden=!copyValue;
  return button
}

function quoteButton(item){
  const button=document.createElement('button');
  button.className='quote-button';
  button.type='button';
  button.textContent=uiText('conversation.quoteButton','引用');
  button.title=uiText('conversation.quoteButtonTitle','点击后才将此消息加入追问');
  button.setAttribute('aria-label',uiText('conversation.quoteButtonAria','点击引用此消息追问'));
  button.addEventListener('click',()=>setQuote(item));
  if(typeof isShareGuest==='function'&&isShareGuest()&&typeof shareGuestInfo==='function'&&shareGuestInfo()?.mode==='view'){
    button.hidden=true;
  }
  return button
}

const GUEST_MSG_PREFIX_RE=/^\[访客\s*·\s*([^\]]{1,40})\]\s*/;

function parseGuestMessageText(rawText){
  const text=String(rawText||'');
  const m=GUEST_MSG_PREFIX_RE.exec(text);
  if(!m)return null;
  return {guestName:m[1].trim()||'访客',body:text.slice(m[0].length)};
}

function processSnippet(text){
  const clean=String(text||'').replace(/```[\s\S]*?```/g,' ').replace(/[#*`>\[\]]/g,' ').replace(/(^|\s)_+|_+(\s|$)/g,'$1$2').replace(/\s+/g,' ').trim();
  return clean.length>52?clean.slice(0,51)+'…':clean
}

const messageDateFormatters=new Map();

function messageDateParts(date,formatter){
  if(!formatter)return [date.getFullYear(),date.getMonth()+1,date.getDate()];
  const parts=formatter.formatToParts(date);
  return ['year','month','day'].map(type=>Number(parts.find(part=>part.type===type).value));
}

function formatMessageTime(ts,now=Date.now()){
  const ms=typeof parseMessageTimeMs==='function'?parseMessageTimeMs(ts):
    (typeof ts==='number'?ts:Date.parse(ts));
  const date=new Date(ms);
  if(!ms||!Number.isFinite(date.getTime()))return '';
  const time=dateTime.format(date);
  if(!time)return '';

  const timeZone=dateTime.resolvedOptions?.().timeZone;
  let formatter=messageDateFormatters.get(timeZone);
  if(timeZone&&!formatter){
    formatter=new Intl.DateTimeFormat('en-US',{
      timeZone,calendar:'gregory',year:'numeric',month:'2-digit',day:'2-digit'
    });
    messageDateFormatters.set(timeZone,formatter);
  }
  const [year,month,day]=messageDateParts(date,formatter);
  const [currentYear,currentMonth,currentDay]=messageDateParts(new Date(now),formatter);
  if(year===currentYear&&month===currentMonth&&day===currentDay)return '今天 '+time;

  // Use UTC only for calendar arithmetic so a DST transition cannot shift the date.
  const yesterday=new Date(0);
  yesterday.setUTCFullYear(currentYear,currentMonth-1,currentDay-1);
  if(year===yesterday.getUTCFullYear()&&month===yesterday.getUTCMonth()+1&&day===yesterday.getUTCDate()){
    return '昨天 '+time;
  }
  return String(month).padStart(2,'0')+'-'+String(day).padStart(2,'0')+' '+time;
}

function formatSubagentTime(ts){
  return '['+(formatMessageTime(ts)||'--:--')+']'
}

function subagentLiveRow(sub){
  const row=document.createElement('div');
  row.className='subagent-live-row';
  if(sub?.id)row.dataset.subagentId=String(sub.id);
  const stamp=document.createElement('span');
  stamp.className='subagent-live-time';
  stamp.textContent=formatSubagentTime(sub?.updated_at);
  const body=document.createElement('div');
  body.className='subagent-live-body';
  const dot=document.createElement('span');
  dot.className='spin-dot subagent-live-dot';
  dot.setAttribute('aria-hidden','true');
  const badge=document.createElement('span');
  badge.className='subagent-live-name';
  const isBgTask=sub?.kind==='background_task'||String(sub?.id||'').startsWith('bg:');
  const nameText=String(sub?.name||'').trim()||(isBgTask?'后台任务':uiText('status.subagentFallback','子代理'));
  badge.textContent=isBgTask?nameText:uiText('status.subagentRowBadge','子代理 · {name}',{name:nameText});
  badge.title=nameText;
  const desc=document.createElement('span');
  desc.className='subagent-live-summary';
  const summaryText=String(sub?.summary||'').trim()||uiText('status.subagentWorking','正在执行任务…');
  desc.textContent=summaryText;
  desc.title=summaryText;
  body.append(dot,badge,desc);
  row.append(stamp,body);
  return row
}

function syncSubagentLiveList(container,subs){
  if(!container)return;
  let listEl=container.querySelector?.('.subagent-live-list');
  if(!Array.isArray(subs)||!subs.length){
    if(listEl)listEl.remove();
    return
  }
  if(!listEl&&typeof document!=='undefined'&&typeof document.createElement==='function'){
    listEl=document.createElement('div');
    listEl.className='subagent-live-list';
    listEl.setAttribute('aria-live','polite');
    container.append(listEl)
  }
  if(!listEl)return;
  const rows=subs.map(subagentLiveRow);
  if(typeof listEl.replaceChildren==='function')listEl.replaceChildren(...rows);
  else{
    listEl.innerHTML='';
    for(const r of rows)listEl.append(r)
  }
}

function subagentLiveCardNode(subs){
  const section=document.createElement('section');
  section.className='message assistant process subagent-live-card';
  section.dataset.live='1';
  const body=document.createElement('div');
  body.className='bubble';
  syncSubagentLiveList(body,subs);
  section.append(body);
  return section
}

function turnMetricsBadgeNode(metrics){
  if(!metrics||typeof metrics!=='object'||typeof document==='undefined'||typeof document.createElement!=='function')return null;
  const text=typeof turnMetricsBadgeText==='function'?turnMetricsBadgeText(metrics):'';
  if(!text)return null;
  const badge=document.createElement('span');
  badge.className='msg-turn-metrics';
  badge.textContent=text;
  const tip=typeof turnUsageTooltip==='function'?turnUsageTooltip(metrics):'';
  if(tip)badge.title=tip;
  return badge
}

function liveThinkingCardNode(metricsText,metricsTitle){
  const section=document.createElement('section');
  section.className='message assistant live-thinking-card';
  section.dataset.live='1';
  const row=document.createElement('div');
  row.className='live-thinking-bar';
  const dot=document.createElement('span');
  dot.className='spin-dot live-thinking-dot';
  dot.setAttribute('aria-hidden','true');
  const label=document.createElement('span');
  label.className='live-thinking-label';
  label.textContent='正在处理当前消息';
  const metric=document.createElement('span');
  metric.className='live-thinking-metrics';
  metric.id='live-thinking-metrics';
  metric.textContent=metricsText||'';
  metric.hidden=!metricsText;
  if(metricsTitle)metric.title=metricsTitle;
  row.append(dot,label,metric);
  section.append(row);
  return section
}

function updateLiveThinkingCard(node,metricsText,metricsTitle){
  if(!node)return;
  const metric=node.querySelector?.('.live-thinking-metrics');
  if(!metric)return;
  metric.textContent=metricsText||'';
  metric.hidden=!metricsText;
  metric.title=metricsTitle||''
}

function updateProcessSummary(node,items,replySource,isLive=false,staleSec=0,activeSubagents=[],liveMetricsText='',liveMetricsTitle=''){
  const steps=items.filter(item=>item.kind!=='compaction');
  const count=steps.length;
  const lastItem=steps[count-1];
  const rawSnippet=lastItem?.text||(Array.isArray(lastItem?.tool_steps)&&lastItem.tool_steps.length?formatToolStepsCopy(lastItem.tool_steps):'');
  const snippet=processSnippet(rawSnippet);
  const subs=isLive&&Array.isArray(activeSubagents)?activeSubagents:[];
  const textEl=node.querySelector?.('.process-summary-text');
  if(textEl){
    if(isLive&&subs.length>0){
      const lead=subs[0];
      const subSnip=lead?.summary?processSnippet(lead.summary):'';
      const more=subs.length>1?'（共 '+subs.length+' 个）':'';
      textEl.textContent='正在执行第 '+count+' 步 · 子代理 '+(lead?.name||uiText('status.subagentFallback','子代理'))+(subSnip?'：'+subSnip:'')+more
    }else{
      textEl.textContent=(isLive?'正在执行第 '+count+' 步':'已执行 '+count+' 步工具调用')+(snippet?' · '+snippet:'')
    }
  }
  const srcEl=node.querySelector?.('.process-pill-src');
  if(srcEl){
    srcEl.textContent=replySource==='cli'?'CLI':'App';
    srcEl.className='process-pill-src'+(replySource==='cli'?' cli':'')
  }
  let metricsEl=node.querySelector?.('.process-pill-metrics');
  if(!metricsEl&&isLive&&liveMetricsText){
    const summaryEl=node.querySelector?.('.process-summary');
    if(summaryEl&&typeof document!=='undefined'&&typeof document.createElement==='function'){
      metricsEl=document.createElement('span');
      metricsEl.className='process-pill-metrics';
      if(srcEl&&srcEl.parentNode===summaryEl&&typeof summaryEl.insertBefore==='function')summaryEl.insertBefore(metricsEl,srcEl);
      else summaryEl.append(metricsEl)
    }
  }
  if(metricsEl){
    if(isLive&&liveMetricsText){
      metricsEl.textContent=liveMetricsText;
      metricsEl.title=liveMetricsTitle||'';
      metricsEl.hidden=false
    }else{
      metricsEl.textContent='';
      metricsEl.title='';
      metricsEl.hidden=true
    }
  }
  const threshold=typeof STALE_RUNNING_SECONDS==='number'?STALE_RUNNING_SECONDS:180;
  const sec=Number(staleSec||0)||0;
  const isStalled=!!(isLive&&sec>=threshold);
  let stalledEl=node.querySelector?.('.process-pill-stalled');
  if(!stalledEl&&isStalled){
    const summaryEl=node.querySelector?.('.process-summary');
    if(summaryEl&&typeof document!=='undefined'&&typeof document.createElement==='function'){
      stalledEl=document.createElement('span');
      stalledEl.className='process-pill-stalled';
      if(srcEl&&srcEl.parentNode===summaryEl&&typeof summaryEl.insertBefore==='function')summaryEl.insertBefore(stalledEl,srcEl);
      else summaryEl.append(stalledEl)
    }
  }
  if(isStalled){
    const mins=Math.max(1,Math.floor(sec/60));
    const fullDuration=typeof staleWaitDuration==='function'
      ?staleWaitDuration(sec)
      :(mins<60?mins+'分钟':(Math.floor(mins/60)+'小时'+(mins%60?(mins%60)+'分':'')));
    node.dataset.stalled='1';
    if(stalledEl){
      stalledEl.textContent=uiText('status.stalledPill','已等待 {duration}无新输出',{duration:fullDuration});
      stalledEl.title=uiText('status.stalledTooltip','已超过 3 分钟未产生新步骤，可能正在等待耗时后台命令或系统权限弹窗');
      stalledEl.hidden=false
    }
  }else{
    delete node.dataset.stalled;
    if(stalledEl){
      stalledEl.textContent='';
      stalledEl.title='';
      stalledEl.hidden=true
    }
  }
  const detailsEl=node.querySelector?.('.process-details');
  if(detailsEl)syncSubagentLiveList(detailsEl,subs);
  if(isLive)node.dataset.live='1';else delete node.dataset.live
}

function isAutoToolSummaryText(item){
  if(!Array.isArray(item?.tool_steps)||!item.tool_steps.length)return false;
  const text=String(item.text||'').trim();
  if(!text)return true;
  return /^调用\s+`[^`]+`/.test(text)&&!text.includes('\n')
}

function hasQuestionToolStep(item){
  return Array.isArray(item?.tool_steps)&&item.tool_steps.some(step=>
    step?.kind==='question'||questionToolNames.has(String(step?.name||'').toLowerCase()));
}

function isQuestionPromptBubble(item){
  if(item?.role!=='assistant'||!(item.asks_question===true||hasQuestionToolStep(item)))return false;
  const kind=item.team_meta?.kind||item.kind;
  if(teamEventCardKinds.has(kind)||['compaction','error','user_confirmation'].includes(kind)||
    ['compaction','error','user_confirmation'].includes(item.kind))return false;
  const hasText=String(item.text||'').trim()&&!isAutoToolSummaryText(item);
  return Boolean(hasText||(Array.isArray(item.images)&&item.images.length));
}

function toolStepRow(step){
  const row=document.createElement('div');
  row.className='tool-step';
  const kind=TOOL_KIND_FALLBACKS[step?.kind]?step.kind:'tool';
  const badge=document.createElement('span');
  badge.className='tool-kind tool-kind-'+kind;
  badge.textContent=uiText('tools.kinds.'+kind,TOOL_KIND_FALLBACKS[kind]);
  const name=document.createElement('code');
  name.className='tool-name';
  name.textContent=String(step?.name||'tool');
  row.append(badge,name);
  if(step?.summary){
    const summary=document.createElement('span');
    summary.className='tool-summary';
    summary.textContent=String(step.summary);
    summary.title=String(step.summary);
    row.append(summary)
  }
  const count=Number(step?.count||1);
  if(count>1){
    const times=document.createElement('span');
    times.className='tool-count';
    times.textContent='×'+count;
    row.append(times)
  }
  return row
}

function toolStepsNode(steps,foldKey){
  const wrap=document.createElement('div');
  wrap.className='tool-steps';
  const initial=steps.slice(0,TOOL_STEPS_PREVIEW);
  for(const step of initial)wrap.append(toolStepRow(step));
  if(steps.length>TOOL_STEPS_PREVIEW){
    const rest=steps.slice(TOOL_STEPS_PREVIEW);
    const expanded=readFoldExpanded(foldKey)===true;
    const extra=document.createElement('div');
    extra.className='tool-steps-extra';
    extra.hidden=!expanded;
    for(const step of rest)extra.append(toolStepRow(step));
    const toggle=document.createElement('button');
    toggle.type='button';
    toggle.className='fold-toggle tool-fold-toggle';
    toggle.dataset.foldKey=foldKey||'';
    toggle.dataset.restCount=String(rest.length);
    const syncLabel=open=>{
      toggle.setAttribute('aria-expanded',String(open));
      toggle.textContent=open
        ?uiText('tools.collapseLess','收起工具调用')
        :uiText('tools.expandMore','展开其余 {count} 项工具调用',{count:rest.length});
      extra.hidden=!open;
      wrap.classList.toggle('is-collapsed',!open)
    };
    syncLabel(expanded);
    toggle.addEventListener('click',event=>{
      event.preventDefault();
      event.stopPropagation();
      const next=extra.hidden;
      writeFoldExpanded(foldKey,next);
      syncLabel(next)
    });
    wrap.append(extra,toggle)
  }
  return wrap
}

function toolStepsFoldNode(steps,foldPrefix){
  const totalCalls=steps.reduce((sum,s)=>sum+(Number(s.count)||1),0);
  const fold=document.createElement('details');
  fold.className='tool-steps-fold';
  const foldKey=foldPrefix+':toolsfold';
  fold.open=readFoldExpanded(foldKey)===true;
  fold.addEventListener('toggle',()=>writeFoldExpanded(foldKey,fold.open));
  const summary=document.createElement('summary');
  summary.textContent=uiText('tools.foldSummary','已调用 {count} 项工具 · 点击展开或收起',{count:totalCalls});
  fold.append(summary,toolStepsNode(steps,foldPrefix+':tools'));
  return fold
}

function attachLongOutputFold(container,text,foldKey,lineThreshold,charThreshold){
  const raw=String(text||'');
  const lines=countTextLines(raw);
  if(lines<=lineThreshold&&raw.length<=charThreshold)return null;
  const expanded=readFoldExpanded(foldKey)===true;
  container.classList?.add('collapsible-output');
  container.classList?.toggle('is-collapsed',!expanded);
  const toggle=document.createElement('button');
  toggle.type='button';
  toggle.className='fold-toggle output-fold-toggle';
  toggle.dataset.foldKey=foldKey||'';
  toggle.dataset.lineCount=String(lines);
  const syncLabel=open=>{
    toggle.setAttribute('aria-expanded',String(open));
    toggle.textContent=open
      ?uiText('longOutput.collapseLines','收起')
      :uiText('longOutput.expandLines','展开全部（共 {count} 行）',{count:lines});
    container.classList?.toggle('is-collapsed',!open)
  };
  syncLabel(expanded);
  toggle.addEventListener('click',event=>{
    event.preventDefault();
    event.stopPropagation();
    const next=container.classList?.contains('is-collapsed');
    writeFoldExpanded(foldKey,next);
    syncLabel(next)
  });
  return toggle
}

function compactionEventNode(item){
  const node=document.createElement('div');
  node.className='compaction-event';
  const {before_tokens:before,after_tokens:after}=item.compaction_meta||{};
  const counts=Number.isFinite(before)&&Number.isFinite(after)
    ?'（'+contextTokensShort(before)+' → '+contextTokensShort(after)+'）':'';
  node.textContent='上下文自动压缩'+counts;
  return node
}

function worktreeResolveSourceTitle(sid,fallbackTitle){
  const task=sid&&typeof tasks!=='undefined'&&Array.isArray(tasks)?tasks.find(t=>t.session_id===sid):null;
  return task?.custom_title||task?.title||fallbackTitle||sid||'未命名会话'
}

function worktreeSourceLinkNode(sid,title){
  const canNavigate=sid&&typeof tasks!=='undefined'&&Array.isArray(tasks)&&
    tasks.some(t=>t.session_id===sid)&&typeof navigateToTask==='function';
  const node=canNavigate?worktreeButton(title,()=>navigateToTask(sid),'worktree-source-link'):
    worktreeNode('span',title,'worktree-source-label');
  node.title=title;
  return node
}

function worktreeChangeScaleText(commitCount,fileCount){
  const files=fileCount>0?fileCount+' 个文件':fileCount===0?'无新增文件变动':'';
  return [commitCount>0?commitCount+' 笔提交':'',files].filter(Boolean).join(' · ')
}

function worktreeChangeSummary(item){
  return item.change_summary?.trim()||item.commits?.[0]?.subject?.trim()||
    (item.change_summary_source==='empty'||(item.commit_count===0&&item.file_count===0)?'无新增代码改动':'')
}

function worktreeShortCommit(hash){
  return String(hash||'').slice(0,8)
}

function worktreeChangeDetailsNode({commits=[],commitCount,filesPreview=[],fileCount,branches=[],targetBranch,merges=[]}){
  if(commits.length<=1&&!branches.length&&!filesPreview.length&&merges.length<=1)return null;
  const details=worktreeNode('details','','worktree-change-details');
  details.open=false;
  details.append(worktreeNode('summary','变更明细'));
  const body=worktreeNode('div','','worktree-change-details-body');
  const sections=[
    ['Worktree 分支',branches.map(branch=>[branch,targetBranch].filter(Boolean).join(' → ')),'worktree-change-branches'],
    [commitCount>commits.length?'提交预览（共 '+commitCount+' 笔）':'提交',
      commits.map(commit=>[worktreeShortCommit(commit.hash),commit.subject].filter(Boolean).join(' · ')),'worktree-change-commits'],
    [fileCount>filesPreview.length?'文件预览（共 '+fileCount+' 个）':'文件',filesPreview,'worktree-change-files'],
    ['合回记录',merges.length>1?merges.map(({summary,shortCommit,branch},index)=>
      [summary,shortCommit,branch].filter(Boolean).join(' · ')||'第 '+(index+1)+' 次合回'):[],'worktree-change-merges'],
  ];
  for(const [label,entries,className] of sections){
    const values=entries.filter(Boolean);
    if(!values.length)continue;
    const list=worktreeNode('ul','',className);
    list.append(...values.map(value=>worktreeNode('li',value)));
    body.append(worktreeNode('strong',label),list)
  }
  details.append(body);
  return details
}

function groupWorktreeBatchSources(sourceSessions){
  const groups=new Map();
  for(const entry of sourceSessions){
    if(!entry)continue;
    const source=typeof entry==='string'?{session_id:entry,title:entry}:entry;
    const sid=source.session_id;
    const key=sid||source;
    if(!groups.has(key))groups.set(key,{
      sid,title:'',explicit:null,summaries:new Set(),commitCount:null,fileCount:null,
      commits:new Map(),filesPreview:new Set(),branches:new Set(),shortCommits:new Set(),merges:[],
    });
    const group=groups.get(key);
    group.title ||= source.title;
    if(source.implicit===false)group.explicit=true;
    else if(source.implicit===true&&group.explicit===null)group.explicit=false;
    if(Number.isInteger(source.commit_count))group.commitCount=(group.commitCount??0)+source.commit_count;
    if(Number.isInteger(source.file_count))group.fileCount=(group.fileCount??0)+source.file_count;
    for(const commit of source.commits||[]){
      const key=worktreeShortCommit(commit.hash)||commit.subject;
      if(key&&!group.commits.has(key))group.commits.set(key,commit)
    }
    for(const file of source.files_preview||[])if(file)group.filesPreview.add(file);
    const {branch_name:branch}=source;
    const shortCommit=worktreeShortCommit(source.merged_commit);
    const summary=worktreeChangeSummary(source);
    if(branch)group.branches.add(branch);
    if(shortCommit)group.shortCommits.add(shortCommit);
    if(summary)group.summaries.add(summary);
    group.merges.push({summary,shortCommit,branch})
  }
  return [...groups.values()].map(({summaries,commits,filesPreview,branches,shortCommits,...group})=>({
    ...group,summaries:[...summaries],commits:[...commits.values()],
    filesPreview:[...filesPreview],branches:[...branches],shortCommits:[...shortCommits],
  }))
}

function worktreeChangeHeadline(summaries,sourceTitle,commitCount,mergeCount=1){
  const line=worktreeNode('div','','worktree-change-headline');
  const headings=worktreeNode('div','','worktree-change-headings');
  headings.append(...(summaries.length?summaries:[sourceTitle]).map(text=>worktreeNode('strong',text,'worktree-change-summary')));
  line.append(headings);
  if(commitCount>1)line.append(worktreeNode('span','共 '+commitCount+' 笔提交','worktree-change-pill'));
  if(mergeCount>1)line.append(worktreeNode('span',mergeCount+' 次合回','worktree-change-pill'));
  return line
}

function worktreeChangeMetaNode(sid,title,summaryVisible,commitCount,fileCount){
  const meta=worktreeNode('div','','worktree-change-meta');
  const scale=worktreeChangeScaleText(commitCount,fileCount);
  if(scale)meta.append(worktreeNode('span',scale,'worktree-change-scale'));
  const source=worktreeSourceLinkNode(sid,title);
  if(summaryVisible)meta.append(source);
  else if(source.tagName.toLowerCase()==='button'){
    source.textContent='查看来源会话';
    source.setAttribute('aria-label','查看来源会话 '+title);
    meta.append(source)
  }
  return meta
}

function worktreeBatchSourcesNode(sourceSessions,targetBranch){
  const list=worktreeNode('ul','','worktree-batch-sources');
  list.setAttribute('role','list');
  for(const group of groupWorktreeBatchSources(sourceSessions)){
    const source=worktreeNode('li','','worktree-batch-source');
    const title=worktreeResolveSourceTitle(group.sid,group.title);
    const summary=worktreeChangeHeadline(group.summaries,title,group.commitCount,group.merges.length);
    if(group.explicit!==null)summary.prepend(worktreeNode('span',group.explicit?'主动发布':'顺带合入',
      'worktree-change-pill '+(group.explicit?'worktree-role-explicit':'worktree-role-implicit')));
    source.append(summary);
    const meta=worktreeChangeMetaNode(group.sid,title,group.summaries.length>0,group.commitCount,group.fileCount);
    if(group.shortCommits.length)meta.append(worktreeNode('code',group.shortCommits.join(' · '),'worktree-change-ref'));
    if(meta.childNodes.length)source.append(meta);
    const details=worktreeChangeDetailsNode({...group,targetBranch});
    if(details)source.append(details);
    list.append(source)
  }
  return list
}

function worktreeDeployEventNode(item){
  const troubleshoot=item.batch_kind==='troubleshoot'||item.kind==='troubleshoot';
  const batch=troubleshoot||!!(item.batch_id||item.batch_seq);
  const sources=typeof item.source_sessions==='string'?[item.source_sessions].filter(Boolean):item.source_sessions;
  const states={
    queued:['排队中','worktree-lifecycle-neutral'],
    running:['主干部署中…','worktree-lifecycle-neutral'],
    completed:['部署完成','worktree-auto-merge-success'],
    blocked:['主干部署受阻',''],
  };
  const [stage,tone]=Object.hasOwn(states,item.event_state)?states[item.event_state]:['主干部署','worktree-lifecycle-neutral'];
  const card=document.createElement('section');
  card.className='worktree-alert worktree-deploy-event '+tone;
  const heading=document.createElement('strong');
  if(batch){
    card.classList.add('worktree-batch-event');
    const batchStage=worktreeBatchStage(item);
    heading.textContent=troubleshoot?'受阻排查与修复 · '+batchStage:
      worktreeBatchName(item.batch_seq)+batchStage+worktreeBatchSize(item.batch_size??sources?.length);
    if(item.batch_id)card.dataset.batchId=item.batch_id;
    if(item.batch_seq)card.dataset.batchSeq=String(item.batch_seq);
    const completed=['已发布','排查已完成'].includes(batchStage);
    card.classList.toggle('worktree-auto-merge-success',completed);
    card.classList.toggle('worktree-lifecycle-neutral',!completed&&!['部署受阻','排查受阻'].includes(batchStage));
  }else heading.textContent=item.title||stage;
  const context=[
    !batch&&item.title&&item.title!==stage?stage:'',
    troubleshoot&&item.target_batch_seq?'针对'+worktreeBatchName(item.target_batch_seq):'',
    item.target_branch?(batch?'目标分支 ':'已合回 ')+item.target_branch:'',
    worktreeShortCommit(item.target_commit||item.merged_commit),
  ].filter(Boolean).join(' · ');
  if(batch){
    heading.className='worktree-event-kicker';
    const header=worktreeNode('header','','worktree-event-header');
    header.append(heading);
    if(context)header.append(worktreeNode('code',context,'worktree-change-ref'));
    card.append(header)
  }else card.append(heading);
  if(!batch&&context){
    const meta=document.createElement('div');
    meta.className='worktree-deploy-event-meta';
    meta.textContent=context;
    card.append(meta)
  }
  if(item.text){
    const text=document.createElement('div');
    text.textContent=!batch&&item.event_state==='blocked'?worktreeDeployBlockerText(item.text):item.text;
    card.append(text)
  }
  if(batch&&Array.isArray(sources)&&sources.length)card.append(worktreeBatchSourcesNode(sources,item.target_branch));
  const sync=item.pre_deploy_sync;
  const syncLabels={
    synced:'部署前已同步远端',
    pushed:'部署前已推送远端',
    up_to_date:'部署前已与远端对齐',
    blocked:'部署前同步远端受阻',
    skipped:'已跳过部署前远端同步',
  };
  if(sync&&Object.hasOwn(syncLabels,sync.state)&&!(sync.state==='skipped'&&sync.reason==='disabled')){
    const label=sync.reason==='manual_skip_once'?'已按本次操作跳过部署前远端同步':sync.message||syncLabels[sync.state];
    const receipt=worktreeNode('div',label,'worktree-pre-deploy-sync');
    if(sync.state==='blocked')receipt.setAttribute('role','alert');
    else receipt.classList.add('worktree-deploy-event-meta');
    card.append(receipt)
  }
  const commit=item.post_deploy_commit;
  if(commit){
    const receipt=worktreePostDeployCommit(commit);
    if(receipt)card.append(receipt)
    else if(commit.state==='skipped'&&commit.message){
      const note=document.createElement('div');
      note.textContent=commit.message;
      card.append(note)
    }
  }
  const details=worktreeErrorDetails(item.error_detail,sync?.error_detail,commit?.error_detail);
  if(details)card.append(details);
  return card
}

function worktreeIntegrationEventNode(item){
  if(item.event_kind==='blocker_dismissed'){
    const card=worktreeNode('section','','worktree-alert worktree-deploy-event worktree-integration-event worktree-lifecycle-neutral');
    card.append(worktreeNode('strong',item.title||'部署受阻已解除','worktree-event-kicker'));
    const note=item.text||item.message;
    if(note&&note!==card.textContent)card.append(worktreeNode('div',note,'worktree-change-note'));
    return card
  }
  const card=worktreeNode('section','','worktree-alert worktree-deploy-event worktree-auto-merge-success worktree-integration-event');
  const header=worktreeNode('header','','worktree-event-header');
  header.append(worktreeNode('strong',item.title||'已合回主干','worktree-event-kicker'));
  const autoMessage='程序自动合回主干';
  const manualMessage='手动合回主干';
  const notes=[item.text,item.message];
  const kind=item.event_kind||item.kind;
  const method=kind==='auto_merge'?'自动合回':kind==='manual_merge'?'手动合回':
    notes.includes(autoMessage)?'自动合回':notes.includes(manualMessage)?'手动合回':'';
  if(method)header.append(worktreeNode('span',method,'worktree-change-pill'));
  const ref=[item.target_branch,worktreeShortCommit(item.merged_commit)].filter(Boolean).join(' · ');
  if(ref)header.append(worktreeNode('code',ref,'worktree-change-ref'));
  card.append(header);

  const title=worktreeResolveSourceTitle(item.source_session_id,item.source_title);
  const summary=worktreeChangeSummary(item);
  card.append(worktreeChangeHeadline(summary?[summary]:[],title,item.commit_count));
  const meta=worktreeChangeMetaNode(item.source_session_id,title,Boolean(summary),item.commit_count,item.file_count);
  if(item.deploy_requested)meta.append(worktreeNode('span','已请求部署','worktree-change-pill'));
  if(meta.childNodes.length)card.append(meta);
  const note=notes.find(text=>text&&text!==autoMessage&&text!==manualMessage);
  if(note)card.append(worktreeNode('div',note,'worktree-change-note'));

  const details=worktreeChangeDetailsNode({
    commits:item.commits??[],commitCount:item.commit_count,filesPreview:item.files_preview??[],fileCount:item.file_count,
    branches:item.branch_name?[item.branch_name]:[],targetBranch:item.target_branch,
  });
  if(details)card.append(details);
  return card
}

function isWorktreeDeployFinal(item){
  const kind=item.team_meta?.kind||item.kind;
  return item.worktree_deploy_child===true&&item.role==='assistant'&&item.phase==='final_answer'&&
    !teamEventCardKinds.has(kind)&&!['system','user_confirmation'].includes(kind)&&item.team_meta?.is_intermediate!==true
}

function processEntry(item,entryKey=''){
  if(item.kind==='compaction')return compactionEventNode(item);
  const line=document.createElement('div');
  line.className='process-entry';
  const stamp=document.createElement('span');
  stamp.className='process-time';
  stamp.textContent='['+(formatMessageTime(item.timestamp)||'--:--')+']';
  const content=document.createElement('div');
  content.className='process-content';
  const sid=typeof selected!=='undefined'&&selected?selected:'';
  const foldPrefix=sid+':proc:'+entryKey+':'+(item.timestamp||'')+':'+String(item.text||'').slice(0,32);
  const hideAutoText=isAutoToolSummaryText(item);
  if(!hideAutoText&&item.text){
    const lines=countTextLines(item.text);
    const isLong=lines>PROCESS_FOLD_LINES||item.text.length>2200;
    if(isLong){
      const textWrap=document.createElement('div');
      textWrap.className='process-text';
      renderMarkdown(textWrap,item.text,item.inline_images||[],{foldPrefix,sessionId:sid});
      const foldBtn=attachLongOutputFold(textWrap,item.text,foldPrefix+':out',PROCESS_FOLD_LINES,2200);
      content.append(textWrap);
      if(foldBtn)content.append(foldBtn)
    }else{
      renderMarkdown(content,item.text,item.inline_images||[],{foldPrefix,sessionId:sid})
    }
  }
  if(Array.isArray(item.tool_steps)&&item.tool_steps.length){
    content.append(toolStepsNode(item.tool_steps,foldPrefix+':tools'))
  }
  const action=document.createElement('div');
  action.className='process-actions';
  action.append(quoteButton(item),copyButton(item));
  line.tabIndex=0;
  line.append(stamp,content,action);
  return line
}

function renderUserConfirmationCard(item){
  const meta=item.team_meta||{};
  const section=document.createElement('section');
  section.className='message user-confirmation-card';
  section.dataset.kind='user_confirmation';
  const head=document.createElement('div');
  head.className='message-head user-confirmation-head';
  const title=document.createElement('strong');
  title.textContent=uiText('conversation.confirmationSubmitted','已提交卡片回复');
  head.append(title);
  if(meta.source==='feishu'){
    const source=document.createElement('span');
    source.className='user-confirmation-source';
    source.textContent=uiText('conversation.confirmationFeishu','飞书');
    head.append(source);
  }
  const time=formatMessageTime(item.timestamp);
  if(time){
    const when=document.createElement('span');
    when.className='user-confirmation-time';
    when.textContent=time;
    head.append(when);
  }
  head.append(copyButton(item));
  const body=document.createElement('div');
  body.className='user-confirmation-body';
  if(Array.isArray(meta.qa_pairs)&&meta.qa_pairs.length){
    const list=document.createElement('div');
    list.className='user-confirmation-list';
    for(const pair of meta.qa_pairs){
      const row=document.createElement('div');
      row.className='user-confirmation-row';
      for(const [className,label,value] of [
        ['user-confirmation-q',uiText('conversation.confirmationQuestion','问'),pair?.question],
        ['user-confirmation-a',uiText('conversation.confirmationAnswer','答'),pair?.answer],
      ]){
        const field=document.createElement('div');
        field.className=className;
        const badge=document.createElement('span');
        badge.className='user-confirmation-label';
        badge.textContent=label;
        const content=document.createElement('span');
        content.textContent=String(value??'');
        field.append(badge,content);
        row.append(field);
      }
      list.append(row);
    }
    body.append(list);
  }else{
    const fallback=document.createElement('div');
    fallback.className='user-confirmation-fallback';
    fallback.textContent=String(item.text??'');
    body.append(fallback);
  }
  section.append(head,body);
  return section
}

function worktreeConflictTriggerNode(item){
  const note=worktreeNode('div','','worktree-conflict-trigger-note');
  const heading=worktreeNode('div','','worktree-conflict-trigger-heading');
  const attempt=item.worktree_conflict_attempt;
  const label=item.worktree_conflict_trigger===true
    ?(item.worktree_conflict_manual?'手动触发解冲突':'系统自动触发解冲突')+(attempt?'（第 '+attempt+' 次）':'')
    :'解冲突内部消息';
  heading.append(worktreeNode('strong',label),copyButton(item));
  note.append(heading);
  if(item.worktree_conflict_branch)note.append(worktreeNode('div','目标分支 '+item.worktree_conflict_branch));
  const files=worktreeList(item.worktree_conflict_files);
  if(files.length){
    const list=worktreeNode('ul','','worktree-conflict-trigger-files');
    for(const file of files)list.append(worktreeNode('li',file));
    note.append(list)
  }
  if(item.text){
    const prompt=worktreeNode('details');
    prompt.append(worktreeNode('summary','内部任务说明'),worktreeNode('pre',item.text));
    note.append(prompt)
  }
  return note
}

const systemTriggerTypes={
  async_watch:['systemTriggerWatch','异步守望','M2 12s3.6-6 10-6 10 6 10 6-3.6 6-10 6-10-6-10-6Zm10 3a3 3 0 1 0 0-6 3 3 0 0 0 0 6Z'],
  schedule:['systemTriggerSchedule','定时任务','M12 7v5l3 2m6-2a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z'],
  schedule_new:['systemTriggerScheduleNew','定时新建会话','M12 7v5l3 2M19 15v6m-3-3h6m-1-6a9 9 0 1 0-9 9h1'],
  post_deploy_continue:['systemTriggerDeploy','部署后续跑','M12 16V3m-5 5 5-5 5 5M4 15v5h16v-5'],
  workflow:['systemTriggerWorkflow','工作流触发','M6 3v11m12-7a7 7 0 0 1-7 7H9m0 3a3 3 0 1 1-6 0 3 3 0 0 1 6 0Zm12-13a3 3 0 1 1-6 0 3 3 0 0 1 6 0Z'],
  gate_rework:['systemTriggerRework','终验返修','M14 6l4 4 3-3a6 6 0 0 1-8 7l-6.5 6.5a2.1 2.1 0 0 1-3-3L10 11a6 6 0 0 1 7-8Z'],
  async_review_fix:['systemTriggerReviewFix','后台审查修复','M14 6l4 4 3-3a6 6 0 0 1-8 7l-6.5 6.5a2.1 2.1 0 0 1-3-3L10 11a6 6 0 0 1 7-8Z'],
};

function systemTriggerNode(item,msgKey){
  const trigger=item.trigger||{};
  const kind=trigger.kind||'';
  const knownType=Object.hasOwn(systemTriggerTypes,kind);
  const [labelKey,labelFallback,iconPath]=knownType?systemTriggerTypes[kind]:['systemTriggerLabel',trigger.label||'系统触发','M13 2 4 14h7l-1 8 10-12h-8Z'];
  const label=uiText('conversation.'+labelKey,labelFallback);
  const summaryText=trigger.summary||item.text||label;
  const note=trigger.user_note;
  const sid=typeof selected!=='undefined'?selected:'',foldKey=(sid||'')+':systrig:'+(item.request_id||msgKey);
  const part=(tag,cls,text)=>{
    const node=document.createElement(tag);
    node.className=cls;
    if(text!==undefined)node.textContent=text;
    return node
  };
  const section=part('section','message system-trigger');
  section.dataset.kind='system_trigger';
  section.dataset.triggerKind=kind;
  const details=part('details','system-trigger-details');
  details.open=readFoldExpanded(foldKey)===true;
  details.dataset.foldKey=foldKey;
  details.addEventListener('toggle',()=>writeFoldExpanded(foldKey,details.open));
  const summary=part('summary','system-trigger-summary');
  const svgNS='http://www.w3.org/2000/svg';
  const icon=document.createElementNS(svgNS,'svg');
  icon.setAttribute('class','system-trigger-icon');
  icon.setAttribute('viewBox','0 0 24 24');
  icon.setAttribute('aria-hidden','true');
  const path=document.createElementNS(svgNS,'path');
  path.setAttribute('d',iconPath);
  icon.append(path);
  const badge=part('span','system-trigger-badge',label);
  badge.title=label;
  const headline=part('span','system-trigger-summary-text',summaryText);
  headline.title=summaryText;
  summary.append(icon,badge,headline);
  if(note){
    const noteText=uiText('conversation.systemTriggerNoteInline','备注：{note}',{note});
    const inline=part('span','system-trigger-note-inline',noteText);
    inline.title=noteText;
    summary.append(inline)
  }
  const time=formatMessageTime(item.timestamp);
  if(time){
    const when=part('time','system-trigger-time',time);
    when.title=time;
    const ms=typeof parseMessageTimeMs==='function'?parseMessageTimeMs(item.timestamp):0;
    if(ms)when.dateTime=new Date(ms).toISOString();
    summary.append(when)
  }
  const chev=part('span','system-trigger-chev');
  chev.setAttribute('aria-hidden','true');
  chev.append(part('span','system-trigger-chev-label',uiText('conversation.systemTriggerDetails','详情')));
  summary.append(chev);

  const body=part('div','system-trigger-body');
  const actions=part('div','system-trigger-actions');
  actions.append(part('span','',uiText('conversation.systemTriggerDescription','Tower 自动触发了这一轮。')),
    copyButton({text:trigger.prompt||summaryText}));
  body.append(actions);
  if(note){
    const noteBlock=part('div','system-trigger-user-note');
    noteBlock.append(part('strong','',uiText('conversation.systemTriggerUserNote','补充备注')),part('div','',note));
    body.append(noteBlock)
  }
  if(Array.isArray(trigger.details)&&trigger.details.length){
    const fields=part('dl','system-trigger-kv');
    for(const field of trigger.details){
      fields.append(part('dt','',field.label),part('dd','',field.value))
    }
    body.append(fields)
  }
  if(trigger.prompt){
    const heading=kind==='workflow'||kind==='schedule_new'
      ?uiText('conversation.systemTriggerTaskPrompt','任务指令')
      :uiText('conversation.systemTriggerResumePrompt','续跑指令');
    body.append(part('strong','system-trigger-prompt-label',heading),part('pre','system-trigger-prompt',trigger.prompt))
  }
  const raw=trigger.raw_context;
  const rawText=typeof raw==='string'?raw:raw&&typeof raw==='object'&&Object.keys(raw).length?JSON.stringify(raw,null,2):'';
  if(rawText){
    const rawDetails=part('details','system-trigger-raw');
    const rawLabel=uiText('conversation.systemTriggerRaw','原始状态数据');
    const copyRaw=copyButton({text:rawText});
    copyRaw.title=uiText('conversation.systemTriggerCopyRaw','复制原始状态数据');
    copyRaw.setAttribute('aria-label',copyRaw.title);
    const rawActions=part('div','system-trigger-actions');
    rawActions.append(copyRaw);
    rawDetails.append(part('summary','',rawLabel),rawActions,part('pre','',rawText));
    body.append(rawDetails)
  }
  details.append(summary,body);
  section.append(details);
  return section
}

function watchOriginBadgeNode(item){
  if(item.role!=='assistant'||!item.watch_origin)return null;
  const origin=item.watch_origin;
  const badge=document.createElement('span');
  badge.className='message-watch-origin';
  badge.textContent=uiText('conversation.watchOrigin','守望自动检查');
  badge.title=[origin.summary,origin.watch_trigger==='periodic_check'
    ?uiText('conversation.watchPeriodicTrigger','定时巡检'):origin.watch_trigger].filter(Boolean).join(' · ');
  return badge;
}

function messageNode(item,msgKey='',renderContext=null){
  if(item.watch_silent_in_progress===true){
    const hidden=document.createElement('section');
    hidden.hidden=true;
    hidden.dataset.watchSilent='true';
    return hidden;
  }
  if(item.role==='event'&&item.kind==='system_trigger')return systemTriggerNode(item,msgKey);
  if(item.worktree_conflict_trigger===true)return worktreeConflictTriggerNode(item);
  if(item.kind==='worktree_integration_event')return worktreeIntegrationEventNode(item);
  if(item.kind==='worktree_deploy_event')return worktreeDeployEventNode(item);
  if(item.kind==='compaction')return compactionEventNode(item);
  if(item.team_meta?.kind==='user_confirmation'||item.kind==='user_confirmation')return renderUserConfirmationCard(item);
  if(item.worktree_conflict_child===true&&item.role==='user')return worktreeConflictTriggerNode(item);
  const sid=typeof selected!=='undefined'&&selected?selected:'';
  if(teamEventCardKinds.has(item.team_meta?.kind)&&typeof renderTeamEventCard==='function'){
    return renderTeamEventCard(item,item.worktree_deploy_child===true?item.worktree_deploy_session_id:sid,renderContext)
  }
  const questionPrompt=isQuestionPromptBubble(item);
  const questionCommentary=questionPrompt&&item.phase!=='final_answer';
  const process=!questionPrompt&&item.role==='assistant'&&item.phase!=='final_answer';
  const teamIntermediate=!process&&!questionPrompt&&item.role==='assistant'&&item.team_meta?.is_intermediate===true&&typeof decorateTeamStepSummary==='function';
  const section=document.createElement('section');
  section.className='message '+item.role+(process?' process':'')+(teamIntermediate?' team-step-folded':'')+(item.role==='user'&&item.confirmation_stage==='preview'?' has-preview-stage':'');
  if(questionCommentary)section.classList.add('is-question-prompt');
  if(teamIntermediate){
    const foldPrefix=sid+':msg:'+msgKey+':'+(item.timestamp||'')+':'+String(item.text||'').slice(0,32);
    const details=document.createElement('details');
    details.className='team-step-details';
    const stepKey=sid?sid+':tstep:'+msgKey:'';
    const savedOpen=stepKey?readFoldExpanded(stepKey):undefined;
    details.open=savedOpen===true;
    if(stepKey){
      details.dataset.foldKey=stepKey;
      details.addEventListener('toggle',()=>writeFoldExpanded(stepKey,details.open));
    }
    const summary=document.createElement('summary');
    summary.className='team-step-summary';
    decorateTeamStepSummary(summary,item);
    const watchBadge=watchOriginBadgeNode(item);
    if(watchBadge)summary.append(watchBadge);
    const body=document.createElement('div');
    body.className='team-step-body bubble markdown';
    const actions=document.createElement('div');
    actions.className='team-step-actions';
    actions.append(quoteButton(item),copyButton(item));
    body.append(actions);
    if(Array.isArray(item.tool_steps)&&item.tool_steps.length)body.append(toolStepsFoldNode(item.tool_steps,foldPrefix));
    const content=document.createElement('div');
    renderMarkdown(content,item.text||'',item.inline_images||[],{foldPrefix,sessionId:sid});
    body.append(content);
    if(item.team_meta?.changed_files?.length&&typeof renderChangedFilesBar==='function'){
      const fbar=renderChangedFilesBar(item.team_meta.changed_files,sid);
      if(fbar)body.append(fbar);
    }
    if(item.images?.length){
      const attachments=document.createElement('div');
      attachments.className='attachments';
      for(const image of item.images){
        if(isVideoAttachment(image)){attachments.append(videoAttachmentNode(image));continue}
        const link=document.createElement('a');
        link.className='attachment';
        link.target='_blank';
        link.rel='noopener noreferrer';
        const preview=document.createElement('img');
        preview.alt=image.alt;
        preview.decoding='async';
        attachManagedImage(preview,link,image.url,{onUrl:url=>{link.href=url}});
        const caption=document.createElement('span');
        caption.textContent=image.alt;
        link.append(preview,caption);
        attachments.append(link);
      }
      body.append(attachments);
    }
    details.append(summary,body);
    section.append(details);
    return section;
  }
  const head=document.createElement('div');
  head.className='message-head';
  const guestParsed=item.role==='user'?parseGuestMessageText(item.text):null;
  const label=document.createElement('strong');
  const hasTeamHead=item.role==='assistant'&&item.team_meta&&typeof decorateTeamAssistantHead==='function'&&decorateTeamAssistantHead(head,label,item,process);
  if(item.role==='user'){
    if(guestParsed)label.textContent=guestParsed.guestName;
    else label.textContent=item.confirmation_stage==='preview'?uiText('conversation.userPreviewLabel','使用者 · 待确认'):uiText('conversation.userLabel','使用者');
  }
  else if(!hasTeamHead)assistantLabel(label,selectedProvider(),process);
  if(questionCommentary){
    const badge=document.createElement('span');
    badge.className='message-context question-prompt-badge';
    badge.textContent=uiText('conversation.questionPrompt','待确认说明');
    head.prepend(label,badge);
  }else if(hasTeamHead)head.prepend(label);else head.append(label);
  if(isWorktreeDeployFinal(item)){
    const badge=document.createElement('span');
    badge.className='worktree-badge worktree-deploy-reply-badge';
    badge.textContent=(item.batch_kind==='troubleshoot'?'主仓排查':'主干部署')+
      (item.worktree_deploy_branch?' · '+item.worktree_deploy_branch:'');
    head.append(badge)
  }
  if(guestParsed){
    const gbadge=document.createElement('span');
    gbadge.className='guest-msg-badge';
    gbadge.textContent='访客';
    gbadge.title='通过共享链接发送的访客消息';
    head.append(gbadge);
  }
  const replySource=item.role==='assistant'?((item.reply_source==='cli'||item.via_cli)?'cli':'app'):null;
  if(item.role==='assistant'&&!hasTeamHead){
    const badge=document.createElement('span');
    badge.className='message-context reply-badge '+(replySource==='cli'?'cli-badge':'app-badge');
    badge.textContent=replySource==='cli'?uiText('conversation.replyCli','CLI'):uiText('conversation.replyApp','App');
    badge.title=replySource==='cli'?uiText('conversation.replyCliTitle','由本机 CLI 回复'):uiText('conversation.replyAppTitle','由桌面端 App 回复');
    head.append(badge)
  }
  const watchBadge=watchOriginBadgeNode(item);
  if(watchBadge)head.append(watchBadge);
  if(item.quote){
    const badge=document.createElement('span');
    badge.className='message-context';
    badge.textContent=uiText('conversation.hasQuote','含引用');
    badge.title=uiText('conversation.hasQuoteTitle','用户主动选择的引用消息');
    head.append(badge)
  }
  if(item.timestamp&&!process){
    const time=formatMessageTime(item.timestamp);
    if(time){
      const when=document.createElement('span');
      when.className='message-time';
      when.textContent=time;
      head.append(when)
    }
  }
  if(item.role==='assistant'&&!process&&item.turn_metrics){
    const mBadge=turnMetricsBadgeNode(item.turn_metrics);
    if(mBadge)head.append(mBadge)
  }
  if(!process)head.append(quoteButton(item),copyButton(item));
  const body=document.createElement('div');
  body.className='bubble markdown';
  const foldPrefix=sid+':msg:'+msgKey+':'+(item.timestamp||'')+':'+String(item.text||'').slice(0,32);
  const hasToolSteps=Array.isArray(item.tool_steps)&&item.tool_steps.length>0;
  if(process){
    const details=document.createElement('details');
    details.className='process-details';
    const procDetailsKey=sid?sid+':pdet:'+msgKey:'';
    const savedOpen=readFoldExpanded(procDetailsKey);
    details.open=savedOpen!==undefined?savedOpen:false;
    if(procDetailsKey)details.addEventListener('toggle',()=>writeFoldExpanded(procDetailsKey,details.open));
    const summary=document.createElement('summary');
    summary.className='process-summary';
    const icon=document.createElement('span');
    icon.className='process-pill-icon';
    icon.setAttribute('aria-hidden','true');
    icon.innerHTML='<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><polyline points="4 6 2 8 4 10"/><polyline points="12 6 14 8 12 10"/><line x1="9.5" y1="4" x2="6.5" y2="12"/></svg>';
    const sumText=document.createElement('span');
    sumText.className='process-summary-text';
    const stalled=document.createElement('span');
    stalled.className='process-pill-stalled';
    stalled.hidden=true;
    const src=document.createElement('span');
    src.className='process-pill-src'+(replySource==='cli'?' cli':'');
    src.textContent=replySource==='cli'?'CLI':'App';
    const chev=document.createElement('span');
    chev.className='process-pill-chev';
    chev.setAttribute('aria-hidden','true');
    chev.textContent='▸';
    summary.append(icon,sumText,stalled,src,chev);
    const entries=document.createElement('div');
    entries.className='process-list';
    entries.append(processEntry(item,msgKey+'-0'));
    details.append(summary,entries);
    body.append(details);
    updateProcessSummary(section,[item],replySource,false)
  }else{
    if(item.quote){
      const cited=document.createElement('div');
      cited.className='quote-preview';
      const quoted=document.createElement('div');
      quoted.className='quote-preview-text';
      quoted.textContent='引用 '+(item.quote.role==='user'?uiText('conversation.userLabel','使用者'):providerName(selectedProvider()))+'：'+item.quote.text;
      cited.append(quoted);
      body.append(cited)
    }
    if(!questionCommentary&&hasToolSteps)body.append(toolStepsFoldNode(item.tool_steps,foldPrefix));
    if(item.role==='user'&&typeof sessionRefChipsNode==='function'){
      const refs=sessionRefChipsNode(item.referenced_sessions);
      if(refs)body.append(refs)
    }
    if(!questionCommentary||!isAutoToolSummaryText(item)){
      const content=document.createElement('div');
      const displayBody=guestParsed?(guestParsed.body||item.text):item.text;
      renderMarkdown(content,displayBody||'',item.inline_images||[],{foldPrefix,sessionId:sid});
      body.append(content);
    }
    if(item.team_meta?.changed_files?.length&&typeof renderChangedFilesBar==='function'){
      const fbar=renderChangedFilesBar(item.team_meta.changed_files,sid);
      if(fbar)body.append(fbar)
    }
  }
  if(item.images?.length){
    const attachments=document.createElement('div');
    attachments.className='attachments';
    for(const image of item.images){
        if(isVideoAttachment(image)){attachments.append(videoAttachmentNode(image));continue}
      const link=document.createElement('a');
      link.className='attachment';
      link.target='_blank';
      link.rel='noopener noreferrer';
      const preview=document.createElement('img');
      preview.alt=image.alt;
      preview.decoding='async';
      attachManagedImage(preview,link,image.url,{onUrl:url=>{link.href=url}});
      const caption=document.createElement('span');
      caption.textContent=image.alt;
      link.append(preview,caption);
      attachments.append(link)
    }
    body.append(attachments)
  }
  if(questionCommentary&&hasToolSteps)body.append(toolStepsFoldNode(item.tool_steps,foldPrefix));
  if(item.next_step?.active)body.append(nextStepNode(item.next_step));
  section.append(head,body);
  return section
}
