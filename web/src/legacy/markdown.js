// Markdown rendering with file and conversation references, carousels, alerts, and preview hooks.

function renderMarkdown(element,source,inlineImages=[],options={}){
  if(typeof marked==='undefined'||typeof DOMPurify==='undefined'){element.textContent=source;return}
  const inPreview=!!options.inPreview,previewBase=options.previewBase||'',previewSid=options.sessionId||(typeof selected!=='undefined'?selected:null);
  const car=inPreview?unwrapCarouselMarkdown(source,part=>marked.parse(part,{gfm:true,breaks:true})):{source,blocks:[]};
  let html=marked.parse(car.source,{gfm:true,breaks:true});
  if(car.blocks.length)html=html.replace(/<p>\s*@@SB_CAROUSEL_(\d+)@@\s*<\/p>|@@SB_CAROUSEL_(\d+)@@/g,(_,a,b)=>car.blocks[Number(a??b)]||'');
  DOMPurify.addHook('beforeSanitizeAttributes',node=>{
    if(node.tagName==='A'){
      const raw=node.getAttribute('href')||'';
      if(/^file:\/\/(?:localhost)?\/[^\s"'<>]+$/i.test(raw))node.setAttribute('data-file-uri',raw);else{
        const cm=/^conversation:\/\/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$/i.exec(raw);
        if(cm)node.setAttribute('data-conv-id',cm[1].toLowerCase());
        else if(inPreview&&raw&&!/^(?:https?:|mailto:|tel:|#|javascript:|data:|blob:)/i.test(raw))node.setAttribute('data-preview-rel',raw);
      }
    }else if(inPreview&&node.tagName==='IMG'){
      const rawSrc=node.getAttribute('src')||'';
      if(rawSrc&&!/^(?:https?:|data:|blob:)/i.test(rawSrc))node.setAttribute('data-local-src',rawSrc);
    }
  });
  // Images get their address from the transport below; parking src here keeps the browser from requesting
  // the raw address the moment the HTML is inserted (over the relay it must never be requested directly).
  DOMPurify.addHook('afterSanitizeAttributes',node=>{
    if(node.tagName==='IMG'&&node.hasAttribute('src')){node.setAttribute('data-tatai-src',node.getAttribute('src'));node.removeAttribute('src')}
  });
  try{
    element.innerHTML=DOMPurify.sanitize(html,{USE_PROFILES:{html:true},ADD_ATTR:['data-file-uri','data-conv-id','data-preview-rel','data-local-src']})
  }finally{DOMPurify.removeHook('beforeSanitizeAttributes');DOMPurify.removeHook('afterSanitizeAttributes')}
  if(inPreview)applyMarkdownAlerts(element);
  for(const link of element.querySelectorAll('a[href]')){
    if(/^https?:$/.test(link.protocol)){link.target='_blank';link.rel='noopener noreferrer'}
  }
  for(const ref of element.querySelectorAll('a[data-file-uri]')){
    const rawUri=ref.getAttribute('data-file-uri'),formatted=formatFileUri(rawUri);
    if(!formatted)continue;
    ref.classList.add('file-ref');
    ref.tabIndex=0;
    ref.setAttribute('role','button');
    ref.title='点击在网页预览：'+formatted;
    const act=async event=>{
      event.preventDefault();
      event.stopPropagation();
      if(typeof openFilePreview==='function'){openFilePreview(rawUri,inPreview?{base:previewBase,sessionId:previewSid,push:true}:{sessionId:previewSid});return}
      if(typeof copyText==='function'&&await copyText(formatted)){
        ref.dataset.copied='1';
        clearTimeout(ref.copyTimer);
        ref.copyTimer=setTimeout(()=>{delete ref.dataset.copied},1400)
      }
    };
    ref.addEventListener('click',act);
    ref.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' ')act(e)})
  }
  if(inPreview){
    for(const ref of element.querySelectorAll('a[data-preview-rel]')){
      const rel=ref.getAttribute('data-preview-rel');
      if(!rel)continue;
      ref.classList.add('file-ref');
      ref.tabIndex=0;
      ref.setAttribute('role','button');
      ref.title='点击预览：'+rel;
      const act=event=>{
        event.preventDefault();
        event.stopPropagation();
        if(typeof openFilePreview==='function')openFilePreview(rel,{base:previewBase,sessionId:previewSid,push:true})
      };
      ref.addEventListener('click',act);
      ref.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' ')act(e)})
    }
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
        if(typeof closeFilePreview==='function')closeFilePreview(true);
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
  for(const code of element.querySelectorAll('code')){
    if(code.closest?.('pre')||code.parentNode?.tagName==='PRE'||code.closest?.('a')||code.parentNode?.tagName==='A')continue;
    const rawRef=previewableCodeRef(code.textContent);
    if(!rawRef)continue;
    code.classList.add('file-code-ref');
    code.setAttribute('role','button');
    code.tabIndex=0;
    code.title='点击在网页预览文件';
    code.dataset.fileRef=rawRef;
    const act=event=>{
      event.preventDefault();
      event.stopPropagation();
      if(typeof openFilePreview==='function')openFilePreview(rawRef,inPreview?{base:previewBase,sessionId:previewSid,push:true}:{sessionId:previewSid})
    };
    code.addEventListener('click',act);
    code.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' ')act(e)})
  }
  for(const checkbox of element.querySelectorAll('input[type="checkbox"]'))checkbox.disabled=true;
  for(const image of element.querySelectorAll('img')){
    const parkedSrc=image.hasAttribute('data-tatai-src')?image.getAttribute('data-tatai-src'):image.getAttribute('src');
    image.removeAttribute('data-tatai-src');
    if(inPreview){
      const rawSrc=image.getAttribute('data-local-src')||parkedSrc||'';
      image.removeAttribute('data-local-src');
      const target=(rawSrc&&!/^(?:https?:|data:|blob:)/i.test(rawSrc)&&previewSid)
        ?('/api/sessions/'+encodeURIComponent(previewSid)+'/file-raw?path='+encodeURIComponent(rawSrc)+(previewBase?'&base='+encodeURIComponent(previewBase):''))
        :rawSrc;
      if(target)Tatai.net.image(target,url=>image.setAttribute('src',url));
      image.loading='lazy';
      image.addEventListener('click',event=>{
        event.preventDefault();
        event.stopPropagation();
        if(typeof openLightbox==='function'){
          const shown=image.currentSrc||image.src;
          if(shown)openLightbox(shown,image.alt);
          else if(target)Tatai.net.image(target,url=>openLightbox(url,image.alt));
        }
      })
    }else{
      const decode=value=>{try{return decodeURIComponent(value)}catch{return value}};
      const mapped=inlineImages.find(ref=>decode(ref.source)===decode(parkedSrc));
      Tatai.net.image(mapped?.url||parkedSrc,url=>image.setAttribute('src',url));
      image.loading='lazy'
    }
  }
  enhanceMarkdownCodeBlocks(element,{inPreview,sessionId:previewSid,foldPrefix:options.foldPrefix||''});
}

function enhanceMarkdownCodeBlocks(element,options={}){
  if(typeof document==='undefined'||typeof element?.querySelectorAll!=='function')return;
  const foldLimit=typeof CODE_FOLD_LINES==='number'?CODE_FOLD_LINES:28;
  const pres=[...element.querySelectorAll('pre')];
  for(const [index,pre] of pres.entries()){
    if(!pre||pre.dataset?.codeEnhanced==='1')continue;
    const parent=pre.parentNode;
    if(!parent||typeof parent.insertBefore!=='function')continue;
    const code=typeof pre.querySelector==='function'?pre.querySelector('code'):null;
    const rawCode=String(code?code.textContent:pre.textContent||'');
    const langMatch=/(?:^|\s)language-([a-z0-9_+#.-]+)/i.exec(code?.className||'');
    const lang=langMatch?langMatch[1]:'';
    const wrap=document.createElement('div');
    wrap.className='code-block-wrap';
    const bar=document.createElement('div');
    bar.className='code-block-bar';
    const langLabel=document.createElement('span');
    langLabel.className='code-block-lang';
    langLabel.textContent=lang||uiText('codeBlock.plainText','代码');
    const copyBtn=document.createElement('button');
    copyBtn.type='button';
    copyBtn.className='code-copy-btn';
    copyBtn.textContent=uiText('codeBlock.copy','复制');
    copyBtn.setAttribute('aria-label',uiText('codeBlock.copyAria','复制代码块'));
    copyBtn.addEventListener('click',async event=>{
      event.preventDefault();
      event.stopPropagation();
      const ok=typeof copyText==='function'?await copyText(rawCode):false;
      copyBtn.textContent=ok?uiText('codeBlock.copied','已复制'):uiText('codeBlock.copyFailed','复制失败');
      copyBtn.classList?.toggle('copied',!!ok);
      clearTimeout(copyBtn.resetTimer);
      copyBtn.resetTimer=setTimeout(()=>{
        copyBtn.textContent=uiText('codeBlock.copy','复制');
        copyBtn.classList?.remove('copied')
      },1600)
    });
    bar.append(langLabel,copyBtn);
    if(pre.dataset)pre.dataset.codeEnhanced='1';
    parent.insertBefore(wrap,pre);
    wrap.append(bar,pre);
    const lineCount=rawCode?rawCode.replace(/\r?\n$/,'').split(/\r?\n/).length:0;
    if(!options.inPreview&&lineCount>foldLimit){
      const foldKey=(options.sessionId||'')+':code:'+(options.foldPrefix||'')+':'+index+':'+lineCount+':'+rawCode.slice(0,40);
      const expanded=typeof readFoldExpanded==='function'&&readFoldExpanded(foldKey)===true;
      wrap.classList?.add('is-foldable');
      wrap.classList?.toggle('is-collapsed',!expanded);
      const foldBtn=document.createElement('button');
      foldBtn.type='button';
      foldBtn.className='fold-toggle code-fold-toggle';
      foldBtn.dataset.foldKey=foldKey;
      foldBtn.dataset.lineCount=String(lineCount);
      const syncLabel=open=>{
        foldBtn.setAttribute('aria-expanded',String(open));
        foldBtn.textContent=open
          ?uiText('codeBlock.collapseLines','收起')
          :uiText('codeBlock.expandLines','展开全部（共 {count} 行）',{count:lineCount});
        wrap.classList?.toggle('is-collapsed',!open)
      };
      syncLabel(expanded);
      foldBtn.addEventListener('click',event=>{
        event.preventDefault();
        event.stopPropagation();
        const next=wrap.classList?.contains('is-collapsed');
        if(typeof writeFoldExpanded==='function')writeFoldExpanded(foldKey,next);
        syncLabel(next)
      });
      wrap.append(foldBtn)
    }
  }
}

const NON_FILE_CODE_NAMES=new Set(['node.js','next.js','vue.js','react.js','three.js','web.dev','nuxt.js','nest.js','express.js','ember.js','svelte.js','angular.js','backbone.js','chart.js','d3.js','p5.js','pixi.js','tone.js','alpine.js','solid.js','lit.dev','deno.land','bun.sh','socket.io','github.com']);
const PREVIEWABLE_EXT_RE=/\.(?:md|markdown|txt|pdf|png|jpg|jpeg|webp|gif|svg|json|yaml|yml|toml|csv|log|html|css|py|js|mjs|cjs|ts|tsx|jsx|swift|kt|java|go|rs|sh|sql)$/i;

function previewableCodeRef(text){
  const raw=String(text||'').trim();
  if(!raw||raw.length>512)return null;
  const stripped=raw.replace(/(?:#L\d+(?:-L?\d+)?|:\d+(?::\d+|-\d+)?)$/i,'');
  if(!stripped)return null;
  if(/\s/.test(stripped)||/^[a-z][a-z0-9+.-]*:\/\//i.test(stripped)||/^[-@]/.test(stripped)||/[()[\]{}<>;=|&$*?`"']/.test(stripped))return null;
  if(NON_FILE_CODE_NAMES.has(stripped.toLowerCase()))return null;
  if(/^(?:\/Users\/|\/tmp\/|\/private\/tmp\/|\/var\/folders\/|~\/)/.test(stripped)){
    const rest=stripped.replace(/^(?:\/Users\/|\/tmp\/|\/private\/tmp\/|\/var\/folders\/|~\/)/,'');
    return rest.length>0?raw:null;
  }
  if(stripped.includes('/')){
    if(stripped.startsWith('/')||stripped.startsWith('//')||!PREVIEWABLE_EXT_RE.test(stripped))return null;
    const base=stripped.split('/').pop()||'';
    return base&&!base.startsWith('.')&&base.indexOf('.')>0?raw:null;
  }
  if(PREVIEWABLE_EXT_RE.test(stripped)&&!stripped.startsWith('.')&&stripped.indexOf('.')>0)return raw;
  return null;
}

function unwrapCarouselMarkdown(source,parseMd){
  const blocks=[];
  const replaced=String(source||'').replace(/^([`~]{3,})carousel[ \t]*\r?\n([\s\S]*?)\r?\n\1[ \t]*(?=\r?\n|$)/gm,(_,fence,body)=>{
    const parts=body.split(/^\s*\x3c!--\s*slide\s*-->\s*$/gmi).map(s=>s.trim()).filter(Boolean);
    const html='<div class="preview-carousel">'+parts.map(part=>'<div class="preview-carousel-slide">'+(parseMd?parseMd(part):part)+'</div>').join('')+'</div>';
    const token='@@SB_CAROUSEL_'+blocks.length+'@@';
    blocks.push(html);
    return '\n'+token+'\n';
  });
  return {source:replaced,blocks};
}

const PREVIEW_ALERT_LABELS={NOTE:'说明',TIP:'提示',IMPORTANT:'重要',WARNING:'注意',CAUTION:'警告'};

function applyMarkdownAlerts(element){
  for(const bq of element.querySelectorAll('blockquote')){
    const firstP=bq.querySelector('p');
    if(!firstP)continue;
    const rawHtml=firstP.innerHTML||'';
    const m=/^\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\](?:<br\s*\/?>|\r?\n|[ \t]+|$)/i.exec(rawHtml);
    if(!m)continue;
    const kind=m[1].toUpperCase();
    bq.classList.add('preview-alert','preview-alert-'+kind.toLowerCase());
    const title=document.createElement('div');title.className='preview-alert-title';title.textContent=PREVIEW_ALERT_LABELS[kind]||kind;
    const rest=rawHtml.slice(m[0].length).trim();
    if(rest)firstP.innerHTML=rest;
    else firstP.remove?.();
    bq.prepend(title);
  }
}
