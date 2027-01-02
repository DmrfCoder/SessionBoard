// Markdown rendering with file and conversation references, carousels, alerts, and preview hooks.

let boardMarkedRef=null,boardMarkedParser=null;

// CJK-friendly CommonMark emphasis (* / ** / ***) and double-tilde strikethrough (~~) rules.
// Standard CommonMark rejects delimiter runs where punctuation touches non-whitespace text without
// spaces (e.g. "**...试跑。**Push", "起草了**「触达承接」**的草稿", "拿到**+0.1885%**增益",
// "中文**`code`**中文"), causing raw ** / ~~ markers to leak in CJK prose.
const MD_CJK_CHAR_SRC='[\\p{sc=Han}\\p{sc=Hiragana}\\p{sc=Katakana}\\p{sc=Hangul}]';
const MD_CJK_PUNCT_SRC='[\\u3001-\\u303F\\uFF01-\\uFF0F\\uFF1A-\\uFF20\\uFF3B-\\uFF40\\uFF5B-\\uFF65\\u2018\\u2019\\u201C\\u201D\\u2014\\u2026\\u00B7\\uFE10-\\uFE1F\\uFE30-\\uFE6F]';
const MD_OPEN_PUNCT_SRC='[\\p{Ps}\\p{Pi}]';
const MD_PUNCT_NO_TILDE='(?!~)[\\p{P}\\p{S}]';
const MD_PUNCT_SPACE_NO_TILDE='(?!~)[\\s\\p{P}\\p{S}]';
const MD_NOT_PUNCT_SPACE_NO_TILDE='(?:[^\\s\\p{P}\\p{S}]|~)';
const MD_CJK_CHAR_RE=new RegExp('^'+MD_CJK_CHAR_SRC+'$','u');
const MD_CJK_PUNCT_RE=new RegExp('^'+MD_CJK_PUNCT_SRC+'$','u');
const MD_CJK_NON_OPEN_PUNCT='(?![*~])(?!'+MD_OPEN_PUNCT_SRC+')'+MD_CJK_PUNCT_SRC;
const MD_ANY_NON_OPEN_PUNCT_AST='(?![*~])(?!'+MD_OPEN_PUNCT_SRC+')'+MD_PUNCT_NO_TILDE;
const MD_EM_STRONG_L_AST=new RegExp('^\\*+(?:((?!\\*)'+MD_PUNCT_NO_TILDE+')|([^\\s*]))?','u');
const MD_EM_STRONG_R_AST=new RegExp(
  '^[^_*]*?__[^_*]*?\\*[^_*]*?(?=__)'
  +'|[^*]+(?=[^*])'
  +'|(?!\\*)'+MD_PUNCT_NO_TILDE+'(\\*+)(?=[\\s]|$)'
  +'|'+MD_NOT_PUNCT_SPACE_NO_TILDE+'(\\*+)(?!\\*)(?='+MD_PUNCT_SPACE_NO_TILDE+'|$)'
  +'|(?:'+MD_CJK_NON_OPEN_PUNCT+'(\\*+)(?='+MD_NOT_PUNCT_SPACE_NO_TILDE+')'
    +'|'+MD_ANY_NON_OPEN_PUNCT_AST+'(\\*+)(?='+MD_CJK_CHAR_SRC+'))'
  +'|(?!\\*)'+MD_PUNCT_SPACE_NO_TILDE+'(\\*+)(?='+MD_NOT_PUNCT_SPACE_NO_TILDE+')'
  +'|[\\s](\\*+)(?!\\*)(?='+MD_PUNCT_NO_TILDE+')'
  +'|(?!\\*)'+MD_PUNCT_NO_TILDE+'(\\*+)(?!\\*)(?='+MD_PUNCT_NO_TILDE+')'
  +'|'+MD_NOT_PUNCT_SPACE_NO_TILDE+'(\\*+)(?='+MD_NOT_PUNCT_SPACE_NO_TILDE+')',
  'gu'
);
const MD_PUNCT_ALL='[\\p{P}\\p{S}]';
const MD_PUNCT_SPACE_ALL='[\\s\\p{P}\\p{S}]';
const MD_NOT_PUNCT_SPACE_ALL='[^\\s\\p{P}\\p{S}]';
const MD_DEL_L=new RegExp('^~~(?:((?!~)'+MD_PUNCT_ALL+')|[^\\s~])','u');
const MD_DEL_R=new RegExp(
  '^[^~]+(?=[^~])'
  +'|(?!~)'+MD_PUNCT_ALL+'(~~)(?=[\\s]|$)'
  +'|'+MD_NOT_PUNCT_SPACE_ALL+'(~~)(?!~)(?='+MD_PUNCT_SPACE_ALL+'|$)'
  +'|(?:'+MD_CJK_NON_OPEN_PUNCT+'(~~)(?!~)(?='+MD_NOT_PUNCT_SPACE_ALL+')'
    +'|(?![~])(?!'+MD_OPEN_PUNCT_SRC+')'+MD_PUNCT_ALL+'(~~)(?!~)(?='+MD_CJK_CHAR_SRC+'))'
  +'|(?!~)'+MD_PUNCT_SPACE_ALL+'(~~)(?='+MD_NOT_PUNCT_SPACE_ALL+')'
  +'|[\\s](~~)(?!~)(?='+MD_PUNCT_ALL+')'
  +'|(?!~)'+MD_PUNCT_ALL+'(~~)(?!~)(?='+MD_PUNCT_ALL+')'
  +'|'+MD_NOT_PUNCT_SPACE_ALL+'(~~)(?='+MD_NOT_PUNCT_SPACE_ALL+')',
  'gu'
);

function parseMarkdownHtml(source){
  if(typeof marked==='undefined')return '';
  if(typeof marked.Marked==='function'){
    if(boardMarkedRef!==marked||!boardMarkedParser){
      boardMarkedRef=marked;
      // Disable GFM single-tilde strikethrough (~text~) so numeric ranges like "4~7 天 ... 4~7 天"
      // are never misparsed as <del>, while preserving standard double-tilde ~~text~~ strikethrough.
      boardMarkedParser=new marked.Marked({
        gfm:true,
        breaks:true,
        tokenizer:{
          emStrong(src,maskedSrc,prevChar=''){
            if(!src.startsWith('*'))return false;
            let match=MD_EM_STRONG_L_AST.exec(src);
            if(!match||(!match[1]&&!match[2]))return;
            const punctAfter=match[1]||'';
            if(
              !punctAfter
              ||!prevChar
              ||this.rules.inline.punctuation.exec(prevChar)
              ||MD_CJK_CHAR_RE.test(prevChar)
              ||MD_CJK_PUNCT_RE.test(punctAfter)
            ){
              const lLength=[...match[0]].length-1;
              let rDelim,rLength,delimTotal=lLength,midDelimTotal=0;
              const isSamePrev=prevChar==='*';
              MD_EM_STRONG_R_AST.lastIndex=0;
              maskedSrc=maskedSrc.slice(-1*src.length+lLength);
              while((match=MD_EM_STRONG_R_AST.exec(maskedSrc))!==null){
                rDelim=match[1]||match[2]||match[3]||match[4]||match[5]||match[6]||match[7]||match[8];
                if(!rDelim)continue;
                rLength=[...rDelim].length;
                if(match[5]||match[6]){
                  delimTotal+=rLength;
                  continue;
                }else if(match[3]||match[4]){
                  if(lLength%3&&!((lLength+rLength)%3)){
                    delimTotal+=rLength;
                    continue;
                  }
                  if(isSamePrev)break;
                }else if(match[7]||match[8]){
                  if(lLength%3&&!((lLength+rLength)%3)){
                    midDelimTotal+=rLength;
                    continue;
                  }
                  if(isSamePrev)break;
                }
                delimTotal-=rLength;
                if(delimTotal>0)continue;
                rLength=Math.min(rLength,rLength+delimTotal+midDelimTotal);
                const lastCharLength=[...match[0]][0].length;
                const raw=src.slice(0,lLength+match.index+lastCharLength+rLength);
                if(Math.min(lLength,rLength)%2){
                  const text=raw.slice(1,-1);
                  return{type:'em',raw,text,tokens:this.lexer.inlineTokens(text)};
                }
                const text=raw.slice(2,-2);
                return{type:'strong',raw,text,tokens:this.lexer.inlineTokens(text)};
              }
            }
            return;
          },
          del(src,maskedSrc,prevChar=''){
            if(!src.startsWith('~~')||src.startsWith('~~~'))return;
            let match=MD_DEL_L.exec(src);
            if(!match)return;
            const punctAfter=match[1]||'';
            if(
              !punctAfter
              ||!prevChar
              ||this.rules.inline.punctuation.exec(prevChar)
              ||MD_CJK_CHAR_RE.test(prevChar)
              ||MD_CJK_PUNCT_RE.test(punctAfter)
            ){
              const lLength=2;
              let rDelim,rLength,delimTotal=lLength;
              MD_DEL_R.lastIndex=0;
              maskedSrc=maskedSrc.slice(-1*src.length+lLength);
              while((match=MD_DEL_R.exec(maskedSrc))!==null){
                rDelim=match[1]||match[2]||match[3]||match[4]||match[5]||match[6]||match[7]||match[8];
                if(!rDelim)continue;
                rLength=[...rDelim].length;
                if(rLength!==lLength)continue;
                if(match[5]||match[6]){
                  delimTotal+=rLength;
                  continue;
                }
                delimTotal-=rLength;
                if(delimTotal>0)continue;
                rLength=Math.min(rLength,rLength+delimTotal);
                const lastCharLength=[...match[0]][0].length;
                const raw=src.slice(0,lLength+match.index+lastCharLength+rLength);
                const text=raw.slice(lLength,-lLength);
                return{type:'del',raw,text,tokens:this.lexer.inlineTokens(text)};
              }
            }
            return;
          }
        }
      });
    }
    return boardMarkedParser.parse(source);
  }
  return marked.parse(source,{gfm:true,breaks:true});
}

function renderMarkdown(element,source,inlineImages=[],options={}){
  if(typeof marked==='undefined'||typeof DOMPurify==='undefined'){element.textContent=source;return}
  const inPreview=!!options.inPreview,previewBase=options.previewBase||'',previewSid=options.sessionId||(typeof selected!=='undefined'?selected:null);
  const vis=preprocessCodexDirectives(source);
  const repaired=typeof Tatai!=='undefined'&&typeof Tatai?.visual?.closeUnclosedVisualFences==='function'
    ?Tatai.visual.closeUnclosedVisualFences(vis.source):vis.source;
  const car=inPreview?unwrapCarouselMarkdown(repaired,part=>parseMarkdownHtml(part)):{source:repaired,blocks:[]};
  let html=parseMarkdownHtml(car.source);
  if(car.blocks.length)html=html.replace(/<p>\s*@@SB_CAROUSEL_(\d+)@@\s*<\/p>|@@SB_CAROUSEL_(\d+)@@/g,(_,a,b)=>car.blocks[Number(a??b)]||'');
  DOMPurify.addHook('beforeSanitizeAttributes',node=>{
    if(node.tagName==='A'){
      const raw=node.getAttribute('href')||'';
      if(/^file:\/\/(?:localhost)?(?:\/|~(?:\/|$))[^\s"'<>]*$/i.test(raw))node.setAttribute('data-file-uri',raw);else{
        const cm=/^conversation:\/\/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$/i.exec(raw);
        if(cm)node.setAttribute('data-conv-id',cm[1].toLowerCase());
        else if(raw&&!node.classList?.contains('attachment')){
          if(inPreview){
            if(!/^(?:https?:|mailto:|tel:|#|javascript:|data:|blob:|about:|vbscript:|sidecar:)/i.test(raw))node.setAttribute('data-preview-rel',raw);
          }else if(isChatLocalLinkRef(raw)){
            node.setAttribute('data-preview-rel',raw);
          }
        }
      }
    }else if(node.tagName==='IMG'){
      const rawSrc=node.getAttribute('src')||'';
      if(inPreview){
        if(rawSrc&&!/^(?:https?:|data:|blob:)/i.test(rawSrc))node.setAttribute('data-local-src',rawSrc);
      }else if(rawSrc&&!/^(?:https?:|data:|blob:|javascript:|vbscript:)/i.test(rawSrc)){
        node.setAttribute('data-local-src',rawSrc);
      }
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
    if(link.hasAttribute('data-preview-rel'))continue;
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
  for(const ref of element.querySelectorAll('a[data-preview-rel]')){
    if(ref.classList?.contains('attachment'))continue;
    const rel=ref.getAttribute('data-preview-rel');
    if(!rel)continue;
    ref.classList.add('file-ref');
    ref.tabIndex=0;
    ref.setAttribute('role','button');
    ref.title='点击预览：'+rel;
    const act=event=>{
      event.preventDefault();
      event.stopPropagation();
      if(typeof openFilePreview==='function')openFilePreview(rel,inPreview?{base:previewBase,sessionId:previewSid,push:true}:{sessionId:previewSid})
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
  let lastDirHint='';
  for(const code of element.querySelectorAll('code')){
    if(code.closest?.('pre')||code.parentNode?.tagName==='PRE'||code.closest?.('a')||code.parentNode?.tagName==='A')continue;
    const rawRef=previewableCodeRef(code.textContent);
    if(!rawRef)continue;
    const isDir=isDirectoryCodeRef(rawRef);
    if(isDir)lastDirHint=stripCodeRefAnchor(rawRef).replace(/\/+$/,'')+'/';
    let effectiveRef=rawRef;
    code.classList.add('file-code-ref');
    code.setAttribute('role','button');
    code.tabIndex=0;
    code.title=isDir?'点击在网页预览目录':'点击在网页预览文件';
    code.dataset.fileRef=rawRef;
    const act=event=>{
      event.preventDefault();
      event.stopPropagation();
      if(typeof openFilePreview==='function')openFilePreview(effectiveRef,inPreview?{base:previewBase,sessionId:previewSid,push:true}:{sessionId:previewSid})
    };
    code.addEventListener('click',act);
    code.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' ')act(e)});
    if(
      !inPreview
      &&previewSid
      &&isPreviewableImageRef(rawRef)
      &&typeof document!=='undefined'
      &&typeof code.parentNode?.insertBefore==='function'
      &&typeof Tatai!=='undefined'
      &&typeof Tatai?.net?.image==='function'
    ){
      const cleanImgRef=stripCodeRefAnchor(rawRef);
      const useHint=!cleanImgRef.includes('/')&&!cleanImgRef.startsWith('~')&&!!lastDirHint;
      const primaryRef=useHint?(lastDirHint+cleanImgRef):cleanImgRef;
      const fallbackRef=useHint?cleanImgRef:null;
      effectiveRef=primaryRef;
      const card=document.createElement('span');
      card.className='inline-code-image-card';
      const img=document.createElement('img');
      img.className='inline-code-image-thumb';
      img.alt=cleanImgRef.split('/').pop()||cleanImgRef;
      img.decoding='async';
      code.parentNode.insertBefore(card,code);
      card.append(img,code);
      const rawUrlFor=ref=>'/api/sessions/'+encodeURIComponent(previewSid)+'/file-raw?path='+encodeURIComponent(ref);
      let triedFallback=!fallbackRef,fellBack=false,lastFailedSrc='';
      const markFallback=()=>{
        if(fellBack)return;
        fellBack=true;
        card.classList.remove('is-img-loading','is-img-error');
        if(img.dataset)delete img.dataset.imgPending;
        card.classList.add('is-fallback');
        img.remove?.();
      };
      const handleImgError=()=>{
        if(fellBack)return;
        const failedSrc=img.getAttribute?.('src')||img.src||'';
        if(failedSrc)lastFailedSrc=failedSrc;
        if(!triedFallback){
          triedFallback=true;
          effectiveRef=fallbackRef;
          img.removeAttribute?.('src');
          loadImg(fallbackRef);
          return;
        }
        markFallback();
      };
      const loadImg=ref=>{
        if(typeof attachManagedImage==='function'){
          attachManagedImage(img,card,rawUrlFor(ref),{
            useAttr:true,
            onUrl:url=>{
              if(fellBack)return false;
              if(triedFallback&&lastFailedSrc&&url===lastFailedSrc){
                handleImgError();
                return false;
              }
              return true;
            },
            onError:handleImgError,
          });
          return;
        }
        const req=Tatai.net.image(rawUrlFor(ref),url=>{
          if(fellBack)return;
          if(!url||(triedFallback&&lastFailedSrc&&url===lastFailedSrc)){
            handleImgError();
            return;
          }
          img.setAttribute('src',url);
          if(!/^(?:blob|data):/i.test(url))img.loading='lazy';
        });
        if(req&&typeof req.then==='function'){
          req.then(url=>{if(!url)handleImgError()}).catch(()=>{handleImgError()});
        }
      };
      if(typeof attachManagedImage!=='function')img.addEventListener('error',handleImgError);
      loadImg(primaryRef);
    }
  }
  for(const checkbox of element.querySelectorAll('input[type="checkbox"]'))checkbox.disabled=true;
  const wrapMdImgSlot=imgNode=>{
    const parent=imgNode.parentNode;
    if(!parent||typeof document==='undefined'||typeof document.createElement!=='function')return null;
    if(parent.classList?.contains?.('md-img-slot'))return parent;
    if(typeof parent.insertBefore!=='function')return null;
    const slot=document.createElement('span');
    slot.className='md-img-slot';
    parent.insertBefore(slot,imgNode);
    slot.append(imgNode);
    return slot;
  };
  for(const image of element.querySelectorAll('img')){
    if(image.classList?.contains('inline-code-image-thumb'))continue;
    const parkedSrc=image.hasAttribute('data-tatai-src')?image.getAttribute('data-tatai-src'):image.getAttribute('src');
    image.removeAttribute('data-tatai-src');
    if(inPreview){
      const rawSrc=image.getAttribute('data-local-src')||parkedSrc||'';
      image.removeAttribute('data-local-src');
      const target=(rawSrc&&!/^(?:https?:|data:|blob:)/i.test(rawSrc)&&previewSid)
        ?('/api/sessions/'+encodeURIComponent(previewSid)+'/file-raw?path='+encodeURIComponent(rawSrc)+(previewBase?'&base='+encodeURIComponent(previewBase):''))
        :rawSrc;
      image.decoding='async';
      if(target){
        if(typeof attachManagedImage==='function')attachManagedImage(image,null,target,{useAttr:true,ensureContainer:()=>wrapMdImgSlot(image)});
        else{
          Tatai.net.image(target,url=>image.setAttribute('src',url));
          if(!/^(?:blob|data):/i.test(image.getAttribute?.('src')||image.src||''))image.loading='lazy';
        }
      }
      image.addEventListener?.('click',event=>{
        event.preventDefault();
        event.stopPropagation();
        if(typeof openLightbox==='function'){
          const shown=image.currentSrc||image.src;
          if(shown)openLightbox(shown,image.alt);
          else if(target)Tatai.net.image(target,url=>openLightbox(url,image.alt));
        }
      })
    }else{
      image.decoding='async';
      const localSrc=image.getAttribute('data-local-src')||'';
      image.removeAttribute('data-local-src');
      const lookupSrc=parkedSrc||localSrc;
      const decode=value=>{try{return decodeURIComponent(value)}catch{return value}};
      const mapped=lookupSrc?inlineImages.find(ref=>ref&&typeof ref.source==='string'&&(ref.source===lookupSrc||decode(ref.source)===decode(lookupSrc))):null;
      const target=mapped?.url||parkedSrc;
      if(target){
        if(typeof attachManagedImage==='function')attachManagedImage(image,null,target,{useAttr:true,ensureContainer:()=>wrapMdImgSlot(image)});
        else{
          Tatai.net.image(target,url=>image.setAttribute('src',url));
          if(!/^(?:blob|data):/i.test(image.getAttribute?.('src')||image.src||''))image.loading='lazy'
        }
      }
    }
  }
  enhanceMarkdownCodeBlocks(element,{inPreview,sessionId:previewSid,foldPrefix:options.foldPrefix||'',source});
  if(vis.visualizations.length)mountCodexVisualizations(element,vis.visualizations,previewSid);
}

const VISUALIZE_CACHE_MAX=24;
const visualizeHtmlCache=new Map();
const visualizeInFlight=new Map();
const visualizeFrames=new Map();
let visualizeFrameSeq=0,visualizeMsgBound=false;
const VISUALIZE_BASE_CSS=':host { display: block; --font-size-base: 14px; --foreground: #18181B; color: #18181B; font-family: inherit; line-height: 1.5; } img { cursor: zoom-in; max-width: 100%; }';
const VISUALIZE_ADD_TAGS=['section','figure','figcaption','svg','path','g','rect','circle','line','polyline','polygon','text','defs','linearGradient','stop'];
const VISUALIZE_FORBID_TAGS=['script','iframe','object','embed','form'];

function preprocessCodexDirectives(source){
  const raw=String(source||'');
  if(!raw.includes('\ue200'))return {source:raw,visualizations:[]};
  const visualizations=[];
  const transformPlain=chunk=>{
    let out=chunk.replace(/\ue200visualize\ue202([^\ue201]*)\ue201/g,(_,jsonText)=>{
      try{
        const spec=JSON.parse(jsonText);
        const path=typeof spec?.path==='string'?spec.path.trim():'';
        if(path){
          const idx=visualizations.length;
          visualizations.push({path,mode:spec?.mode==='wide'?'wide':'normal'});
          return '\n\n@@SB_VISUALIZE_'+idx+'@@\n\n';
        }
      }catch{}
      return '';
    });
    out=out.replace(/\ue200(?!visualize\ue202)[a-z0-9_.-]+(?:\ue202[^\ue201]*)?\ue201/gi,'');
    return out;
  };
  let result='',plain='',i=0,n=raw.length;
  const flushPlain=()=>{if(plain){result+=transformPlain(plain);plain=''}};
  while(i<n){
    const atLineStart=i===0||raw[i-1]==='\n';
    if(atLineStart){
      let j=i,spaces=0;
      while(j<n&&raw[j]===' '&&spaces<3){j++;spaces++}
      const ch=raw[j];
      if(ch==='`'||ch==='~'){
        let k=j;
        while(k<n&&raw[k]===ch)k++;
        const fenceLen=k-j;
        if(fenceLen>=3){
          const lineEnd=raw.indexOf('\n',k);
          const rest=lineEnd<0?raw.slice(k):raw.slice(k,lineEnd);
          if(ch!=='`'||!rest.includes('`')){
            flushPlain();
            let pos=lineEnd<0?n:lineEnd+1;
            while(pos<n){
              const nextEnd=raw.indexOf('\n',pos);
              const line=nextEnd<0?raw.slice(pos):raw.slice(pos,nextEnd);
              const trimmed=line.replace(/\r$/,'');
              let c=0,cs=0;
              while(c<trimmed.length&&trimmed[c]===' '&&cs<3){c++;cs++}
              let cl=c;
              while(cl<trimmed.length&&trimmed[cl]===ch)cl++;
              const closed=(cl-c)>=fenceLen&&/^[ \t]*$/.test(trimmed.slice(cl));
              pos=nextEnd<0?n:nextEnd+1;
              if(closed)break;
            }
            result+=raw.slice(i,pos);
            i=pos;
            continue;
          }
        }
      }
    }
    if(raw[i]==='`'){
      let k=i;
      while(k<n&&raw[k]==='`')k++;
      const tickLen=k-i;
      let scan=k,found=-1;
      while(scan<n){
        if(raw[scan]==='\n'){
          let p=scan+1;
          while(p<n&&(raw[p]===' '||raw[p]==='\t'||raw[p]==='\r'))p++;
          if(p<n&&raw[p]==='\n')break;
          scan++;
          continue;
        }
        if(raw[scan]==='`'){
          let e=scan;
          while(e<n&&raw[e]==='`')e++;
          if(e-scan===tickLen){found=e;break}
          scan=e;
        }else{
          scan++;
        }
      }
      if(found>=0){
        flushPlain();
        result+=raw.slice(i,found);
        i=found;
        continue;
      }
      plain+=raw.slice(i,k);
      i=k;
      continue;
    }
    plain+=raw[i++];
  }
  flushPlain();
  return {source:result,visualizations};
}

function readVisualizeCache(key){
  if(!visualizeHtmlCache.has(key))return undefined;
  const val=visualizeHtmlCache.get(key);
  visualizeHtmlCache.delete(key);
  visualizeHtmlCache.set(key,val);
  return val;
}

function writeVisualizeCache(key,html){
  if(visualizeHtmlCache.has(key))visualizeHtmlCache.delete(key);
  visualizeHtmlCache.set(key,html);
  while(visualizeHtmlCache.size>VISUALIZE_CACHE_MAX){
    const oldest=visualizeHtmlCache.keys().next().value;
    visualizeHtmlCache.delete(oldest);
  }
}

function isVisualizeRelayShell(){
  if(typeof previewIsRelayShell==='function')return previewIsRelayShell();
  return typeof Tatai!=='undefined'&&(Boolean(Tatai?.shell)||Tatai?.relay?.mode==='relay'||Tatai?.net?.isRelay===true);
}

function sanitizeVisualizeCss(css){
  return String(css||'')
    .replace(/@import\b[^;]*(?:;|$)/gi,'')
    .replace(/url\(\s*['"]?\s*(?:https?:|\/\/|javascript:)[^)]*\)/gi,'none')
    .replace(/expression\s*\([^)]*\)/gi,'none');
}

function splitVisualizeHtml(rawHtml){
  const styles=[];
  const markup=String(rawHtml||'').replace(/\x3cstyle\b[^>]*>([\s\S]*?)\x3c\/style>/gi,(_,body)=>{
    const cleaned=sanitizeVisualizeCss(body).trim();
    if(cleaned)styles.push(cleaned);
    return '';
  });
  return {styles,markup};
}

function visualizeDirname(filePath){
  const clean=String(filePath||'').replace(/[\\/]+$/,'');
  const idx=Math.max(clean.lastIndexOf('/'),clean.lastIndexOf('\\'));
  if(idx<0)return '';
  return idx===0?'/':clean.slice(0,idx);
}

function ensureVisualizeMessageListener(){
  if(visualizeMsgBound||typeof window==='undefined'||typeof window.addEventListener!=='function')return;
  visualizeMsgBound=true;
  window.addEventListener('message',event=>{
    const data=event?.data;
    if(!data||typeof data!=='object'||typeof data.__sbVisId!=='string')return;
    const iframe=visualizeFrames.get(data.__sbVisId);
    if(!iframe||event.source!==iframe.contentWindow)return;
    if(typeof iframe.isConnected==='boolean'&&!iframe.isConnected){
      visualizeFrames.delete(data.__sbVisId);
      return;
    }
    if(Number.isFinite(data.height)&&data.height>0){
      const clamped=Math.max(40,Math.min(8000,Math.ceil(data.height)));
      iframe.style.height=clamped+'px';
    }
    if(typeof data.lightboxSrc==='string'&&data.lightboxSrc){
      const src=data.lightboxSrc.trim();
      if(/^(?:data:image\/|blob:|https?:\/\/)/i.test(src)&&typeof openLightbox==='function'){
        openLightbox(src,String(data.lightboxAlt||''));
      }
    }
  });
}

function buildVisualizeSrcdoc(rawHtml,frameToken){
  const baseStyle='\x3cstyle>:root{--font-size-base:14px;--foreground:#18181B}html,body{margin:0;padding:0;color:#18181B;font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI",sans-serif;line-height:1.5;background:transparent;overflow:hidden}img{cursor:zoom-in;max-width:100%}\x3c/style>';
  const tokenLiteral=JSON.stringify(frameToken);
  const bridgeScript='\x3cscript>(function(){var id='+tokenLiteral+';function sendH(){var h=Math.max(document.documentElement?document.documentElement.scrollHeight:0,document.body?document.body.scrollHeight:0);if(h>0)parent.postMessage({__sbVisId:id,height:h},"*")}if(typeof ResizeObserver==="function"){var ro=new ResizeObserver(sendH);if(document.documentElement)ro.observe(document.documentElement);if(document.body)ro.observe(document.body)}window.addEventListener("load",sendH);document.addEventListener("click",function(e){var img=e.target&&e.target.closest?e.target.closest("img"):null;if(!img)return;e.preventDefault();parent.postMessage({__sbVisId:id,lightboxSrc:img.currentSrc||img.src||"",lightboxAlt:img.alt||""},"*")});sendH();})();\x3c/script>';
  const src=String(rawHtml||'');
  if(/<html\b/i.test(src)){
    let doc=src;
    if(/<head\b[^>]*>/i.test(doc))doc=doc.replace(/<head\b[^>]*>/i,m=>m+baseStyle);
    else doc=doc.replace(/<html\b[^>]*>/i,m=>m+'\x3chead>'+baseStyle+'\x3c/head>');
    if(/<\/body>/i.test(doc))doc=doc.replace(/<\/body>/i,bridgeScript+'\x3c/body>');
    else doc+=bridgeScript;
    return doc;
  }
  return '<!doctype html>\x3chtml>\x3chead>\x3cmeta charset="utf-8">'+baseStyle+'\x3c/head>\x3cbody>'+src+bridgeScript+'\x3c/body>\x3c/html>';
}

function renderVisualizeStatic(card,rawHtml,spec,sid){
  const {styles,markup}=splitVisualizeHtml(rawHtml);
  const host=document.createElement('div');
  host.className='codex-visualize-host';
  let root,useShadow=false;
  if(typeof host.attachShadow==='function'){
    root=host.attachShadow({mode:'open'});
    useShadow=true;
  }else{
    root=document.createElement('div');
    root.className='codex-visualize-inner';
    host.append(root);
  }
  const styleEl=document.createElement('style');
  const baseCss=useShadow?VISUALIZE_BASE_CSS:VISUALIZE_BASE_CSS.replace(/:host\b/g,'.codex-visualize-inner');
  styleEl.textContent=styles.length?baseCss+'\n'+styles.join('\n'):baseCss;
  const content=document.createElement('div');
  content.className='codex-visualize-content';
  DOMPurify.addHook('beforeSanitizeAttributes',node=>{
    if(node.tagName==='IMG'){
      const rawSrc=(node.getAttribute('src')||'').trim();
      if(rawSrc&&!/^(?:https?:|data:|blob:)/i.test(rawSrc)){
        node.setAttribute('data-vis-local-src',rawSrc);
        node.removeAttribute('src');
      }
    }
  });
  try{
    content.innerHTML=DOMPurify.sanitize(markup,{
      ADD_TAGS:VISUALIZE_ADD_TAGS,
      ADD_ATTR:['data-vis-local-src'],
      FORBID_TAGS:VISUALIZE_FORBID_TAGS,
    });
  }finally{
    DOMPurify.removeHook('beforeSanitizeAttributes');
  }
  const baseDir=visualizeDirname(spec.path);
  const bindVisualizeImg=(img,target)=>{
    if(!target)return;
    const cached=typeof Tatai!=='undefined'&&typeof Tatai.net?.peekImage==='function'?Tatai.net.peekImage(target):null;
    if(cached){img.setAttribute('src',cached);return}
    if(typeof observeRemoteLazyImage==='function'&&typeof isRemoteImageTransport==='function'&&isRemoteImageTransport()){
      observeRemoteLazyImage(img,()=>{Tatai.net.image(target,url=>img.setAttribute('src',url))});
      return
    }
    Tatai.net.image(target,url=>img.setAttribute('src',url))
  };
  for(const img of content.querySelectorAll('img')){
    const localSrc=img.getAttribute('data-vis-local-src')||'';
    let target='';
    if(localSrc){
      img.removeAttribute('data-vis-local-src');
      target=sid
        ?('/api/sessions/'+encodeURIComponent(sid)+'/file-raw?path='+encodeURIComponent(localSrc)+(baseDir?'&base='+encodeURIComponent(baseDir):''))
        :localSrc;
      bindVisualizeImg(img,target);
    }else{
      const curSrc=(img.getAttribute('src')||'').trim();
      if(curSrc&&!/^(?:https?:|data:|blob:)/i.test(curSrc)&&sid){
        target='/api/sessions/'+encodeURIComponent(sid)+'/file-raw?path='+encodeURIComponent(curSrc)+(baseDir?'&base='+encodeURIComponent(baseDir):'');
        bindVisualizeImg(img,target);
      }
    }
    img.addEventListener('click',event=>{
      event.preventDefault();
      event.stopPropagation();
      if(typeof openLightbox==='function'){
        const shown=img.currentSrc||img.src;
        if(shown)openLightbox(shown,img.alt||'');
        else if(target)Tatai.net.image(target,url=>openLightbox(url,img.alt||''));
      }
    });
  }
  root.append(styleEl,content);
  card.replaceChildren(host);
}

function renderVisualizeInteractive(card,rawHtml){
  ensureVisualizeMessageListener();
  if(visualizeFrames.size>32){
    for(const [k,frame] of visualizeFrames.entries()){
      if(typeof frame.isConnected==='boolean'&&!frame.isConnected)visualizeFrames.delete(k);
    }
  }
  const frameToken='sbvis_'+(++visualizeFrameSeq)+'_'+Math.random().toString(36).slice(2,10);
  const iframe=document.createElement('iframe');
  iframe.className='codex-visualize-frame';
  iframe.setAttribute('sandbox','allow-scripts');
  iframe.setAttribute('referrerpolicy','no-referrer');
  iframe.srcdoc=buildVisualizeSrcdoc(rawHtml,frameToken);
  visualizeFrames.set(frameToken,iframe);
  card.replaceChildren(iframe);
}

function renderVisualizeFallback(card,spec,sid){
  const box=document.createElement('div');
  box.className='codex-visualize-fallback';
  const label=document.createElement('span');
  label.textContent='无法内联加载可视化对比';
  const btn=document.createElement('button');
  btn.type='button';
  btn.className='codex-visualize-fallback-link';
  btn.textContent='点击预览文件';
  btn.addEventListener('click',event=>{
    event.preventDefault();
    event.stopPropagation();
    if(typeof openFilePreview==='function')openFilePreview(spec.path,{sessionId:sid});
  });
  box.append(label,btn);
  card.replaceChildren(box);
}

function renderVisualizeContent(card,rawHtml,spec,sid){
  const interactive=!isVisualizeRelayShell()&&/\x3cscript\b|\x3ccanvas\b/i.test(rawHtml);
  if(interactive)renderVisualizeInteractive(card,rawHtml);
  else renderVisualizeStatic(card,rawHtml,spec,sid);
}

function fetchVisualizeHtml(sid,path){
  const cacheKey=sid+':'+path;
  const cached=readVisualizeCache(cacheKey);
  if(cached!==undefined)return Promise.resolve(cached);
  if(visualizeInFlight.has(cacheKey))return visualizeInFlight.get(cacheKey);
  const rawUrl='/api/sessions/'+encodeURIComponent(sid)+'/file-raw?path='+encodeURIComponent(path);
  const promise=(async()=>{
    const response=await Tatai.net.request(rawUrl,{cache:'no-store',priority:'low'});
    if(!response||!response.ok)throw Error('HTTP '+(response?.status||'error'));
    const text=await response.text();
    writeVisualizeCache(cacheKey,text);
    return text;
  })().finally(()=>{visualizeInFlight.delete(cacheKey)});
  visualizeInFlight.set(cacheKey,promise);
  return promise;
}

function createCodexVisualizeCard(spec,sid){
  const card=document.createElement('div');
  card.className='codex-visualize-card';
  card.setAttribute('data-mode',spec.mode==='wide'?'wide':'normal');
  if(!sid){
    renderVisualizeFallback(card,spec,sid);
    return card;
  }
  const cacheKey=sid+':'+spec.path;
  const cached=readVisualizeCache(cacheKey);
  if(cached!==undefined){
    renderVisualizeContent(card,cached,spec,sid);
    return card;
  }
  const loading=document.createElement('div');
  loading.className='codex-visualize-loading';
  loading.textContent='正在加载可视化对比…';
  card.append(loading);
  fetchVisualizeHtml(sid,spec.path)
    .then(rawHtml=>{renderVisualizeContent(card,rawHtml,spec,sid)})
    .catch(()=>{renderVisualizeFallback(card,spec,sid)});
  return card;
}

function replaceDomNode(oldNode,newNodes){
  if(!oldNode)return;
  if(typeof oldNode.replaceWith==='function'){oldNode.replaceWith(...newNodes);return}
  const parent=oldNode.parentNode;
  if(!parent)return;
  if(typeof parent.insertBefore==='function'){
    for(const n of newNodes)parent.insertBefore(n,oldNode);
    oldNode.remove?.();
    return;
  }
  const list=parent._nodes||parent.children;
  if(Array.isArray(list)){
    const idx=list.indexOf(oldNode);
    if(idx>=0){
      for(const n of newNodes)n.parentNode=parent;
      list.splice(idx,1,...newNodes);
      oldNode.parentNode=null;
    }
  }
}

function mountCodexVisualizations(element,visualizations,sid){
  if(typeof document==='undefined'||!element||!visualizations.length)return;
  const mounted=new Set();
  const walk=node=>{
    const kids=[...(node.childNodes||node.children||[])];
    for(const child of kids){
      if(!child)continue;
      const tag=child.tagName;
      if(tag==='PRE'||tag==='CODE')continue;
      if(tag==='P'){
        const m=/^\s*@@SB_VISUALIZE_(\d+)@@\s*$/.exec(child.textContent||'');
        if(m){
          const idx=Number(m[1]);
          if(idx>=0&&idx<visualizations.length&&!mounted.has(idx)){
            mounted.add(idx);
            replaceDomNode(child,[createCodexVisualizeCard(visualizations[idx],sid)]);
            continue;
          }
        }
      }
      if(child.nodeType===3||tag==='#TEXT'){
        const text=child.textContent||'';
        if(text.includes('@@SB_VISUALIZE_')){
          const parts=[];
          let last=0,matched=false;
          const re=/@@SB_VISUALIZE_(\d+)@@/g;
          let m;
          while((m=re.exec(text))){
            const idx=Number(m[1]);
            if(idx<0||idx>=visualizations.length||mounted.has(idx))continue;
            mounted.add(idx);
            matched=true;
            if(m.index>last)parts.push(document.createTextNode(text.slice(last,m.index)));
            parts.push(createCodexVisualizeCard(visualizations[idx],sid));
            last=m.index+m[0].length;
          }
          if(matched){
            if(last<text.length)parts.push(document.createTextNode(text.slice(last)));
            replaceDomNode(child,parts);
          }
        }
        continue;
      }
      walk(child);
    }
  };
  walk(element);
}

const DIAGRAM_VIEW_CACHE_MAX=128;
const MERMAID_STREAM_DELAY=180;
const diagramViewCache=new Map();
const mermaidStreamTimers=new Map();

function isStreamingDiagramMarkdown({inPreview,sessionId,source}){
  if(inPreview)return false;
  if(!sessionId||typeof selected==='undefined'||selected!==sessionId||typeof serverMessages==='undefined'||
    typeof tasks==='undefined'||typeof conversationIsRunning!=='function')return false;
  const latest=serverMessages.findLast(item=>item.kind!=='compaction');
  if(latest?.role!=='assistant'||latest.text!==source)return false;
  const task=tasks.find(item=>item.session_id===sessionId);
  return conversationIsRunning(task,typeof followup!=='undefined'?followup?.status:null);
}

function mountMermaidCodePreview({wrap,bar,pre,foldBtn,langLabel,copyBtn,rendered,viewKey}){
  const {dataUrl,width,height,diagramLabel}=rendered;
  const altText=uiText('codeBlock.mermaidAlt','Mermaid 图表预览');
  const open=()=>{if(typeof openLightbox==='function')openLightbox(dataUrl,altText)};
  const stage=makeDiagramImage(dataUrl,altText,open,{width,height});
  const ratio=width/Math.max(1,height);
  if(width>=720&&ratio>=1.7)stage.classList.add('is-wide-diagram');
  let scrollHint;
  if(width>=1200&&ratio>=2.2){
    stage.classList.add('is-ultra-wide-diagram');
    scrollHint=document.createElement('div');
    scrollHint.className='mermaid-mobile-scroll-hint';
    scrollHint.textContent=uiText('codeBlock.mermaidScrollHint','左右滑动查看 · 点图放大');
    wrap.insertBefore(scrollHint,pre);
  }
  mountDiagramCodePreview({wrap,bar,pre,foldBtn,langLabel,copyBtn,stage,scrollHint,viewKey,open,
    label:diagramLabel?'mermaid · '+diagramLabel:uiText('codeBlock.mermaidLang','mermaid · 图表')});
}

function makeDiagramImage(dataUrl,altText,open,dimensions){
  const stage=document.createElement('div');
  stage.className='mermaid-preview-stage';
  const trigger=document.createElement('button');
  trigger.type='button';
  trigger.className='mermaid-preview-trigger';
  trigger.setAttribute('aria-label',uiText('codeBlock.mermaidZoomAria','放大查看图表'));
  trigger.addEventListener('click',event=>{
    event.stopPropagation();
    open();
  });
  const img=document.createElement('img');
  img.className='mermaid-preview-img';
  img.alt=altText;
  img.decoding='async';
  if(dimensions){
    img.setAttribute('width',Math.max(1,Math.round(dimensions.width)));
    img.setAttribute('height',Math.max(1,Math.round(dimensions.height)));
  }
  img.src=dataUrl;
  trigger.append(img);
  stage.append(trigger);
  return stage;
}

function mountDiagramCodePreview({wrap,bar,pre,foldBtn,langLabel,copyBtn,stage,scrollHint,viewKey,open,
  label,kind='mermaid',onPreview}){
  wrap.insertBefore(stage,pre);

  const actions=document.createElement('div');
  actions.className='code-block-actions';
  const viewSwitch=document.createElement('div');
  viewSwitch.className='mermaid-view-switch';
  viewSwitch.setAttribute('role','group');
  viewSwitch.setAttribute('aria-label',uiText('codeBlock.mermaidViewSwitchAria','切换图表预览与源码'));
  const zoomBtn=document.createElement('button');
  zoomBtn.type='button';
  zoomBtn.className='mermaid-zoom-btn';
  zoomBtn.textContent=uiText('codeBlock.mermaidZoom','放大');
  zoomBtn.setAttribute('aria-label',uiText('codeBlock.mermaidZoomAria','放大查看图表'));
  zoomBtn.addEventListener('click',event=>{
    event.stopPropagation();
    open();
  });
  actions.append(viewSwitch,zoomBtn,copyBtn);
  bar.append(actions);
  langLabel.textContent=label;
  wrap.classList.add('has-'+kind+'-preview');

  const viewButtons=new Map();
  const syncView=view=>{
    const isPreview=view==='preview';
    wrap.classList.toggle('is-'+kind+'-preview',isPreview);
    wrap.dataset[kind+'View']=view;
    stage.hidden=!isPreview;
    if(scrollHint)scrollHint.hidden=!isPreview;
    pre.hidden=isPreview;
    zoomBtn.hidden=!isPreview;
    if(foldBtn)foldBtn.hidden=isPreview;
    for(const [mode,btn] of viewButtons){
      btn.classList.toggle('is-active',mode===view);
      btn.setAttribute('aria-pressed',String(mode===view))
    }
    if(isPreview)onPreview?.(()=>syncView('source'));
  };
  for(const [view,label] of [
    ['preview',uiText('codeBlock.mermaidPreview','预览')],
    ['source',uiText('codeBlock.mermaidSource','源码')],
  ]){
    const btn=document.createElement('button');
    btn.type='button';
    btn.className='mermaid-view-btn';
    btn.textContent=label;
    btn.addEventListener('click',event=>{
      event.preventDefault();
      event.stopPropagation();
      diagramViewCache.delete(viewKey);
      diagramViewCache.set(viewKey,view);
      if(diagramViewCache.size>DIAGRAM_VIEW_CACHE_MAX)diagramViewCache.delete(diagramViewCache.keys().next().value);
      syncView(view)
    });
    viewButtons.set(view,btn);
    viewSwitch.append(btn)
  }
  syncView(diagramViewCache.get(viewKey)||'preview');
}

function showSvgVisualFailure(bar){
  bar.removeAttribute('data-svg-preview-pending');
  bar.classList.add('has-visual-feedback');
  const status=document.createElement('span');
  status.className='visual-diagram-status';
  status.setAttribute('role','status');
  status.textContent=uiText('codeBlock.svgVisualFailed','SVG 渲染失败，已切回源码');
  bar.append(status);
}

function mountVisualCodePreview(visual,kind,rawCode,preview,streaming){
  if(kind==='svg'){
    const result=visual.sanitizeVisualSvg(rawCode);
    if(!result.ok){
      if(streaming&&!/<\/svg\s*>/i.test(rawCode))preview.bar.setAttribute('data-svg-preview-pending','');
      else showSvgVisualFailure(preview.bar);
      return;
    }
    const altText=uiText('codeBlock.svgAlt','SVG 图表预览');
    const open=()=>{if(typeof openLightbox==='function')openLightbox(result.dataUrl,altText)};
    const {width,height}=result;
    const dimensions=width>0&&height>0?{width,height}:null;
    const stage=makeDiagramImage(result.dataUrl,altText,open,dimensions);
    let scrollHint;
    if(dimensions&&width>=720){
      stage.classList.add('is-wide-diagram');
      if(width>=1200&&width/Math.max(1,height)>=2.2)stage.classList.add('is-ultra-wide-diagram');
      scrollHint=document.createElement('div');
      scrollHint.className='mermaid-mobile-scroll-hint';
      scrollHint.textContent=uiText('codeBlock.mermaidScrollHint','左右滑动查看 · 点图放大');
      preview.wrap.insertBefore(scrollHint,preview.pre);
    }
    mountDiagramCodePreview({...preview,kind:'visual',open,stage,scrollHint,
      label:uiText('codeBlock.svgLang','SVG · 矢量图')});
    return;
  }
  const title=uiText('codeBlock.htmlVisualTitle','HTML 交互图');
  const stage=document.createElement('div');
  stage.className='visual-html-stage';
  let mounted=false;
  let status;
  mountDiagramCodePreview({...preview,kind:'visual',stage,label:title,
    open:()=>{if(typeof openVisualLightbox==='function')openVisualLightbox(rawCode,title)},
    onPreview:showSource=>{
      if(mounted)return;
      mounted=true;
      status?.remove();
      visual.mountHtml(stage,rawCode,{title,onError:()=>{
        mounted=false;
        status=document.createElement('span');
        status.className='visual-diagram-status';
        status.setAttribute('role','status');
        status.textContent=uiText('codeBlock.htmlVisualFailed','交互图加载失败');
        preview.bar.append(status);
        showSource();
      }});
    }
  });
}

function renderMermaidCodeBlock(mermaid,rawCode,preview){
  const {wrap,bar,copyBtn,viewKey}=preview;
  let feedback,status,retryBtn;

  function showStatus(message,canRetry=false){
    if(!feedback){
      feedback=document.createElement('div');
      feedback.className='mermaid-feedback';
      status=document.createElement('span');
      status.className='mermaid-status';
      status.setAttribute('role','status');
      retryBtn=document.createElement('button');
      retryBtn.type='button';
      retryBtn.className='mermaid-retry-btn';
      retryBtn.textContent=uiText('codeBlock.mermaidRetry','重试');
      retryBtn.addEventListener('click',event=>{
        event.preventDefault();
        event.stopPropagation();
        if(!retryBtn.hidden)render(true);
      });
      feedback.append(status,retryBtn);
      bar.insertBefore(feedback,copyBtn);
      bar.classList.add('has-mermaid-feedback');
    }
    status.textContent=message;
    retryBtn.hidden=!canRetry;
  }

  function complete(rendered,retrying){
    if(rendered?.ok&&rendered.dataUrl){
      if(retrying)diagramViewCache.delete(viewKey);
      mountMermaidCodePreview({...preview,rendered});
    }else if(rendered?.reason!=='unsupported'){
      let message;
      switch(rendered?.reason){
        case 'timeout': message=uiText('codeBlock.mermaidTimeout','图表加载超时'); break;
        case 'syntax': message=uiText('codeBlock.mermaidSyntax','图表语法异常'); break;
        default: message=uiText('codeBlock.mermaidFailed','图表渲染失败');
      }
      showStatus(message,true);
      return;
    }
    feedback?.remove();
    bar.classList.remove('has-mermaid-feedback');
  }

  function render(retrying=false){
    try{
      const rendered=mermaid.render(rawCode);
      if(typeof rendered?.then!=='function'){
        complete(rendered,retrying);
        return;
      }
      showStatus(uiText('codeBlock.mermaidLoading','图表加载中…'));
      const settle=result=>{
        if(wrap.isConnected)complete(result,retrying);
      };
      Promise.resolve(rendered).then(settle,()=>settle({ok:false,reason:'render'}));
    }catch{
      complete({ok:false,reason:'render'},retrying);
    }
  }

  render();
}

function enhanceMarkdownCodeBlocks(element,options={}){
  if(typeof document==='undefined'||typeof element?.querySelectorAll!=='function')return;
  const foldLimit=typeof CODE_FOLD_LINES==='number'?CODE_FOLD_LINES:28;
  const pres=[...element.querySelectorAll('pre')];
  const delayedMermaidRenders=[];
  let streaming;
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
    let foldBtn;
    if(!options.inPreview&&lineCount>foldLimit){
      const foldKey=(options.sessionId||'')+':code:'+(options.foldPrefix||'')+':'+index+':'+lineCount+':'+rawCode.slice(0,40);
      const expanded=typeof readFoldExpanded==='function'&&readFoldExpanded(foldKey)===true;
      wrap.classList?.add('is-foldable');
      wrap.classList?.toggle('is-collapsed',!expanded);
      foldBtn=document.createElement('button');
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
    const language=lang.toLowerCase();
    const visual=typeof Tatai!=='undefined'?Tatai?.visual:null;
    const kind=visual?.classifyVisualCodeBlock(language,rawCode);
    if(kind){
      const viewKey=(options.sessionId||'')+':visual:'+(options.foldPrefix||'')+':'+index+':'+rawCode.length+':'+rawCode.slice(0,40);
      if(kind==='svg')streaming??=isStreamingDiagramMarkdown(options);
      mountVisualCodePreview(visual,kind,rawCode,{wrap,bar,pre,foldBtn,langLabel,copyBtn,viewKey},streaming);
      continue;
    }
    if(language!=='mermaid'&&language!=='mmd')continue;
    const mermaid=typeof Tatai!=='undefined'?Tatai?.mermaid:null;
    if(typeof mermaid?.render!=='function')continue;
    const viewKey=(options.sessionId||'')+':mermaid:'+(options.foldPrefix||'')+':'+index+':'+rawCode.length+':'+rawCode.slice(0,40);
    const preview={wrap,bar,pre,foldBtn,langLabel,copyBtn,viewKey};
    const cached=mermaid.getCached?.(rawCode);
    if(cached){mountMermaidCodePreview({...preview,rendered:cached});continue}
    const render=()=>renderMermaidCodeBlock(mermaid,rawCode,preview);
    streaming??=isStreamingDiagramMarkdown(options);
    if(streaming){
      const supported=mermaid.isSupported?.(rawCode);
      if(supported===false)continue;
      if(supported)mermaid.warmup?.();
      delayedMermaidRenders.push(()=>{if(wrap.isConnected)render()});
    }else render();
  }
  if(delayedMermaidRenders.length){
    const messageKey=options.foldPrefix?.match(/:(?:msg|proc):server-\d+(?:-\d+)?:/)?.[0]||'';
    const key=(options.sessionId||'')+messageKey;
    clearTimeout(mermaidStreamTimers.get(key));
    mermaidStreamTimers.set(key,setTimeout(()=>{
      mermaidStreamTimers.delete(key);
      for(const render of delayedMermaidRenders)render();
    },MERMAID_STREAM_DELAY));
  }
}

const NON_FILE_CODE_NAMES=new Set(['node.js','next.js','vue.js','react.js','three.js','web.dev','nuxt.js','nest.js','express.js','ember.js','svelte.js','angular.js','backbone.js','chart.js','d3.js','p5.js','pixi.js','tone.js','alpine.js','solid.js','lit.dev','deno.land','bun.sh','socket.io','github.com']);
const PREVIEWABLE_EXT_RE=/\.(?:md|markdown|mdx|txt|pdf|png|jpg|jpeg|webp|gif|svg|bmp|ico|json|jsonl|yaml|yml|toml|csv|tsv|log|html|css|scss|less|xml|plist|ini|cfg|conf|xcconfig|pbxproj|py|js|mjs|cjs|ts|tsx|jsx|swift|kt|java|go|rs|c|h|cpp|cc|hpp|m|mm|rb|php|sh|bash|zsh|sql)$/i;
const PREVIEWABLE_IMAGE_EXT_RE=/\.(?:png|jpe?g|webp|gif|svg|bmp)$/i;
const RELATIVE_DIR_CODE_RE=/^[A-Za-z0-9_.\u4e00-\u9fa5-]+(?:\/[A-Za-z0-9_.\u4e00-\u9fa5-]+)*\/$/;

function stripCodeRefAnchor(ref){
  return String(ref||'').trim().replace(/(?:#L\d+(?:-L?\d+)?|:\d+(?::\d+|-\d+)?)$/i,'');
}

function isPreviewableImageRef(ref){
  const stripped=stripCodeRefAnchor(ref);
  return !!stripped&&PREVIEWABLE_IMAGE_EXT_RE.test(stripped);
}

function isDirectoryCodeRef(ref){
  const stripped=stripCodeRefAnchor(ref);
  if(!stripped)return false;
  if(stripped==='~'||stripped==='~/')return true;
  if(stripped.endsWith('/'))return true;
  if(/^(?:\/Users\/|\/tmp\/|\/private\/tmp\/|\/var\/folders\/|~\/)/.test(stripped)){
    const base=stripped.split('/').pop()||'';
    return !!base&&!base.includes('.');
  }
  return false;
}

function isChatLocalLinkRef(raw){
  const text=String(raw||'').trim();
  if(!text)return false;
  if(/^[a-z][a-z0-9+.-]*:/i.test(text)||text.startsWith('//')||text.startsWith('#'))return false;
  if(/^\/(?:api|assets)(?:\/|$)/i.test(text))return false;
  if(text==='~'||text.startsWith('~/')||/^\/(?:Users|tmp|private\/tmp|var\/folders)\//.test(text))return previewableCodeRef(raw)!==null;
  if(text.startsWith('./')||text.startsWith('../'))return true;
  return previewableCodeRef(text)!==null;
}

function previewableCodeRef(text){
  if(/[\r\n\t]/.test(String(text||'')))return null;
  const raw=String(text||'').trim();
  if(!raw||raw.length>512)return null;
  const stripped=stripCodeRefAnchor(raw);
  if(!stripped)return null;
  if(/^[a-z][a-z0-9+.-]*:\/\//i.test(stripped)||/^[-@]/.test(stripped)||/[()[\]{}<>;=|&$*?`"']/.test(stripped))return null;
  if(NON_FILE_CODE_NAMES.has(stripped.toLowerCase()))return null;
  if(stripped==='~'||stripped==='~/')return raw;
  if(/^(?:\/Users\/|\/tmp\/|\/private\/tmp\/|\/var\/folders\/|~\/)/.test(stripped)){
    if(/[^\S ]| {2,}|(?:^|\/) | (?:\/|$)|(?:^|\s)--?[a-zA-Z0-9]/.test(stripped))return null;
    if(stripped.includes(' ')&&!PREVIEWABLE_EXT_RE.test(stripped)&&!stripped.endsWith('/')&&!stripped.includes('/Library/Application Support/'))return null;
    const rest=stripped.replace(/^(?:\/Users\/|\/tmp\/|\/private\/tmp\/|\/var\/folders\/|~\/)/,'');
    return rest.length>0?raw:null;
  }
  if(/\s/.test(stripped))return null;
  if(stripped.endsWith('/')){
    if(stripped.startsWith('/')||stripped.startsWith('.')||stripped.length<3)return null;
    if(/(?:^|\/)\.\.(?:\/|$)/.test(stripped))return null;
    if(NON_FILE_CODE_NAMES.has(stripped.replace(/\/+$/,'').toLowerCase()))return null;
    return RELATIVE_DIR_CODE_RE.test(stripped)?raw:null;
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
