// Markdown rendering with file and conversation references.

function renderMarkdown(element,source,inlineImages=[]){
  if(typeof marked==='undefined'||typeof DOMPurify==='undefined'){element.textContent=source;return}
  const html=marked.parse(source,{gfm:true,breaks:true});
  DOMPurify.addHook('beforeSanitizeAttributes',node=>{
    if(node.tagName!=='A')return;
    const raw=node.getAttribute('href')||'';
    if(/^file:\/\/(?:localhost)?\/[^\s"'<>]+$/i.test(raw))node.setAttribute('data-file-uri',raw);else{
      const cm=/^conversation:\/\/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$/i.exec(raw);
      if(cm)node.setAttribute('data-conv-id',cm[1].toLowerCase())
    }
  });
  // Images get their address from the transport below; parking src here keeps the browser from requesting
  // the raw address the moment the HTML is inserted (over the relay it must never be requested directly).
  DOMPurify.addHook('afterSanitizeAttributes',node=>{
    if(node.tagName==='IMG'&&node.hasAttribute('src')){node.setAttribute('data-tatai-src',node.getAttribute('src'));node.removeAttribute('src')}
  });
  try{
    element.innerHTML=DOMPurify.sanitize(html,{USE_PROFILES:{html:true},ADD_ATTR:['data-file-uri','data-conv-id']})
  }finally{DOMPurify.removeHook('beforeSanitizeAttributes');DOMPurify.removeHook('afterSanitizeAttributes')}
  for(const link of element.querySelectorAll('a[href]')){
    if(/^https?:$/.test(link.protocol)){link.target='_blank';link.rel='noopener noreferrer'}
  }
  for(const ref of element.querySelectorAll('a[data-file-uri]')){
    const formatted=formatFileUri(ref.getAttribute('data-file-uri'));
    if(!formatted)continue;
    ref.classList.add('file-ref');
    ref.tabIndex=0;
    ref.setAttribute('role','button');
    ref.title='点击复制本地路径：'+formatted;
    const act=async event=>{
      event.preventDefault();
      event.stopPropagation();
      if(await copyText(formatted)){
        ref.dataset.copied='1';
        clearTimeout(ref.copyTimer);
        ref.copyTimer=setTimeout(()=>{delete ref.dataset.copied},1400)
      }
    };
    ref.addEventListener('click',act);
    ref.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' ')act(e)})
  }
  for(const ref of element.querySelectorAll('a[data-conv-id]')){
    const cid=ref.getAttribute('data-conv-id');
    ref.classList.add('conv-ref');
    ref.tabIndex=0;
    ref.setAttribute('role','button');
    ref.title='点击定位会话或复制会话 ID：'+cid;
    const act=async event=>{
      event.preventDefault();
      event.stopPropagation();
      const hit=tasks.find(t=>t.session_id===cid||t.native_session_id===cid);
      if(hit){
        if(hostFilter!=='all'&&hostFilter!==hit.provider){hostFilter='all';listSignature=''}
        navigateToTask(hit.session_id,true);
        return
      }
      if(await copyText(cid)){
        ref.dataset.copied='1';
        clearTimeout(ref.copyTimer);
        ref.copyTimer=setTimeout(()=>{delete ref.dataset.copied},1400)
      }
    };
    ref.addEventListener('click',act);
    ref.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' ')act(e)})
  }
  for(const checkbox of element.querySelectorAll('input[type="checkbox"]'))checkbox.disabled=true;
  for(const image of element.querySelectorAll('img')){
    const source=image.hasAttribute('data-tatai-src')?image.getAttribute('data-tatai-src'):image.getAttribute('src');
    image.removeAttribute('data-tatai-src');
    const decode=value=>{try{return decodeURIComponent(value)}catch{return value}};
    const mapped=inlineImages.find(ref=>decode(ref.source)===decode(source));
    Tatai.net.image(mapped?.url||source,url=>image.setAttribute('src',url));
    image.loading='lazy'
  }
}
