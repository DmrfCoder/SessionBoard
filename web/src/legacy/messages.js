// Message bubbles, process entries, and their copy and quote buttons.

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

function copyButton(item){
  const button=document.createElement('button');
  button.className='quote-button copy-button';
  button.type='button';
  button.textContent='复制';
  button.title='复制这条消息的文字';
  button.setAttribute('aria-label','复制这条消息');
  button.addEventListener('click',async event=>{
    event.preventDefault();
    event.stopPropagation();
    const ok=await copyText(item.text||'');
    button.textContent=ok?'已复制':'复制失败';
    clearTimeout(button.resetTimer);
    button.resetTimer=setTimeout(()=>{button.textContent='复制'},1500)
  });
  button.hidden=!item.text;
  return button
}

function quoteButton(item){
  const button=document.createElement('button');
  button.className='quote-button';
  button.type='button';
  button.textContent='引用此条';
  button.title='点击后才将此消息加入追问';
  button.setAttribute('aria-label','点击引用此消息追问');
  button.addEventListener('click',()=>setQuote(item));
  return button
}

function processEntry(item){
  const line=document.createElement('div');
  line.className='process-entry';
  const stamp=document.createElement('span');
  stamp.className='process-time';
  const d=new Date(item.timestamp);
  stamp.textContent=Number.isNaN(d.getTime())?'[--:--]':'['+dateTime.format(d)+']';
  const content=document.createElement('div');
  content.className='process-content';
  renderMarkdown(content,item.text,item.inline_images||[]);
  const action=document.createElement('div');
  action.className='process-actions';
  action.append(quoteButton(item),copyButton(item));
  line.tabIndex=0;
  line.append(stamp,content,action);
  return line
}

function messageNode(item){
  const process=item.role==='assistant'&&item.phase!=='final_answer';
  const section=document.createElement('section');
  section.className='message '+item.role+(process?' process':'');
  const head=document.createElement('div');
  head.className='message-head';
  const label=document.createElement('strong');
  if(item.role==='user')label.textContent=item.confirmation_stage==='preview'?'使用者 · 待确认':'使用者';else assistantLabel(label,selectedProvider(),process);
  head.append(label);
  if(item.role==='assistant'){
    const replySource=(item.reply_source==='cli'||item.via_cli)?'cli':'app';
    const badge=document.createElement('span');
    badge.className='message-context reply-badge '+(replySource==='cli'?'cli-badge':'app-badge');
    badge.textContent=replySource==='cli'?'CLI':'App';
    badge.title=replySource==='cli'?'由本机 CLI 回复':'由桌面端 App 回复';
    head.append(badge)
  }
  if(item.quote){
    const badge=document.createElement('span');
    badge.className='message-context';
    badge.textContent='含引用';
    badge.title='用户主动选择的引用消息';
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
  if(process){
    const details=document.createElement('details');
    details.className='process-details';
    details.open=!finalOnly;
    const summary=document.createElement('summary');
    summary.textContent='过程记录 · 点击展开或收起';
    const entries=document.createElement('div');
    entries.className='process-list';
    entries.append(processEntry(item));
    details.append(summary,entries);
    body.append(details)
  }else{
    if(item.quote){
      const cited=document.createElement('div');
      cited.className='quote-preview';
      const quoted=document.createElement('div');
      quoted.className='quote-preview-text';
      quoted.textContent='引用 '+(item.quote.role==='user'?'使用者':providerName(selectedProvider()))+'：'+item.quote.text;
      cited.append(quoted);
      body.append(cited)
    }
    const content=document.createElement('div');
    renderMarkdown(content,item.text,item.inline_images||[]);
    body.append(content)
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
