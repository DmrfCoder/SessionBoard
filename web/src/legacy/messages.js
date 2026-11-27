// Message bubbles, unified tool-step lists, collapsible long outputs, and copy/quote buttons.

const CODE_FOLD_LINES=28,PROCESS_FOLD_LINES=28,TOOL_STEPS_PREVIEW=4;
const foldExpandedByKey=new Map();
const TOOL_KIND_FALLBACKS={command:'命令',read:'读取',edit:'编辑',search:'搜索',web:'网页',agent:'代理',question:'提问',tool:'工具'};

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
  const m=/^file:\/\/(?:localhost)?(\/[^#?\s]*)(?:#L(\d+)(?:-L?(\d+))?)?$/i.exec(uri||'');
  if(!m)return null;
  let p=m[1];
  try{p=decodeURIComponent(p)}catch{}
  return p+(m[2]?':'+m[2]+(m[3]?'-'+m[3]:''):'')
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
  return button
}

function processSnippet(text){
  const clean=String(text||'').replace(/```[\s\S]*?```/g,' ').replace(/[#*_`>\[\]]/g,' ').replace(/\s+/g,' ').trim();
  return clean.length>52?clean.slice(0,51)+'…':clean
}

function updateProcessSummary(node,items,replySource,isLive=false){
  const count=items.length;
  const lastItem=items[count-1];
  const rawSnippet=lastItem?.text||(Array.isArray(lastItem?.tool_steps)&&lastItem.tool_steps.length?formatToolStepsCopy(lastItem.tool_steps):'');
  const snippet=processSnippet(rawSnippet);
  const textEl=node.querySelector?.('.process-summary-text');
  if(textEl)textEl.textContent=(isLive?'正在执行第 '+count+' 步':'已执行 '+count+' 步工具调用')+(snippet?' · '+snippet:'');
  const srcEl=node.querySelector?.('.process-pill-src');
  if(srcEl){
    srcEl.textContent=replySource==='cli'?'CLI':'App';
    srcEl.className='process-pill-src'+(replySource==='cli'?' cli':'')
  }
  if(isLive)node.dataset.live='1';else delete node.dataset.live
}

function isAutoToolSummaryText(item){
  if(!Array.isArray(item?.tool_steps)||!item.tool_steps.length)return false;
  const text=String(item.text||'').trim();
  if(!text)return true;
  return /^调用\s+`[^`]+`/.test(text)&&!text.includes('\n')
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

function processEntry(item,entryKey=''){
  const line=document.createElement('div');
  line.className='process-entry';
  const stamp=document.createElement('span');
  stamp.className='process-time';
  const d=new Date(item.timestamp);
  stamp.textContent=Number.isNaN(d.getTime())?'[--:--]':'['+dateTime.format(d)+']';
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

function messageNode(item,msgKey=''){
  const sid=typeof selected!=='undefined'&&selected?selected:'';
  if((item.team_meta?.kind==='handoff'||item.team_meta?.kind==='checkpoint')&&typeof renderTeamEventCard==='function'){
    return renderTeamEventCard(item,sid)
  }
  const process=item.role==='assistant'&&item.phase!=='final_answer';
  const section=document.createElement('section');
  section.className='message '+item.role+(process?' process':'')+(item.role==='user'&&item.confirmation_stage==='preview'?' has-preview-stage':'');
  const head=document.createElement('div');
  head.className='message-head';
  const label=document.createElement('strong');
  const hasTeamHead=item.role==='assistant'&&item.team_meta&&typeof decorateTeamAssistantHead==='function'&&decorateTeamAssistantHead(head,label,item,process);
  if(item.role==='user')label.textContent=item.confirmation_stage==='preview'?uiText('conversation.userPreviewLabel','使用者 · 待确认'):uiText('conversation.userLabel','使用者');
  else if(!hasTeamHead)assistantLabel(label,selectedProvider(),process);
  if(hasTeamHead)head.prepend(label);else head.append(label);
  const replySource=item.role==='assistant'?((item.reply_source==='cli'||item.via_cli)?'cli':'app'):null;
  if(item.role==='assistant'&&!hasTeamHead){
    const badge=document.createElement('span');
    badge.className='message-context reply-badge '+(replySource==='cli'?'cli-badge':'app-badge');
    badge.textContent=replySource==='cli'?uiText('conversation.replyCli','CLI'):uiText('conversation.replyApp','App');
    badge.title=replySource==='cli'?uiText('conversation.replyCliTitle','由本机 CLI 回复'):uiText('conversation.replyAppTitle','由桌面端 App 回复');
    head.append(badge)
  }
  if(item.quote){
    const badge=document.createElement('span');
    badge.className='message-context';
    badge.textContent=uiText('conversation.hasQuote','含引用');
    badge.title=uiText('conversation.hasQuoteTitle','用户主动选择的引用消息');
    head.append(badge)
  }
  if(item.timestamp&&!process){
    const d=new Date(item.timestamp);
    if(!Number.isNaN(d.getTime())){
      const when=document.createElement('span');
      when.textContent=dateTime.format(d);
      head.append(when)
    }
  }
  if(!process)head.append(quoteButton(item),copyButton(item));
  const body=document.createElement('div');
  body.className='bubble markdown';
  const foldPrefix=sid+':msg:'+msgKey+':'+(item.timestamp||'')+':'+String(item.text||'').slice(0,32);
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
    const src=document.createElement('span');
    src.className='process-pill-src'+(replySource==='cli'?' cli':'');
    src.textContent=replySource==='cli'?'CLI':'App';
    const chev=document.createElement('span');
    chev.className='process-pill-chev';
    chev.setAttribute('aria-hidden','true');
    chev.textContent='▸';
    summary.append(icon,sumText,src,chev);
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
    if(Array.isArray(item.tool_steps)&&item.tool_steps.length){
      const totalCalls=item.tool_steps.reduce((sum,s)=>sum+(Number(s.count)||1),0);
      const fold=document.createElement('details');
      fold.className='tool-steps-fold';
      const foldKey=foldPrefix+':toolsfold';
      fold.open=readFoldExpanded(foldKey)===true;
      fold.addEventListener('toggle',()=>writeFoldExpanded(foldKey,fold.open));
      const summary=document.createElement('summary');
      summary.textContent=uiText('tools.foldSummary','已调用 {count} 项工具 · 点击展开或收起',{count:totalCalls});
      fold.append(summary,toolStepsNode(item.tool_steps,foldPrefix+':tools'));
      body.append(fold)
    }
    const content=document.createElement('div');
    renderMarkdown(content,item.text,item.inline_images||[],{foldPrefix,sessionId:sid});
    body.append(content);
    if(item.team_meta?.changed_files?.length&&typeof renderChangedFilesBar==='function'){
      const fbar=renderChangedFilesBar(item.team_meta.changed_files,sid);
      if(fbar)body.append(fbar)
    }
  }
  if(item.images?.length){
    const attachments=document.createElement('div');
    attachments.className='attachments';
    for(const image of item.images){
      const link=document.createElement('a');
      link.className='attachment';
      Tatai.net.image(image.url,url=>link.href=url);
      link.target='_blank';
      link.rel='noopener noreferrer';
      const preview=document.createElement('img');
      Tatai.net.image(image.url,url=>preview.src=url);
      preview.alt=image.alt;
      preview.loading='lazy';
      const caption=document.createElement('span');
      caption.textContent=image.alt;
      link.append(preview,caption);
      attachments.append(link)
    }
    body.append(attachments)
  }
  if(item.next_step?.active)body.append(nextStepNode(item.next_step));
  section.append(head,body);
  return section
}
