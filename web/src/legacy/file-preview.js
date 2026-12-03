// In-web file and folder preview modal.

let filePreviewOpen=false,previewStack=[],previewCurrent=null,previewAbort=null,previewBlobUrls=[],previewAssetMsgHandler=null;

function formatByteSize(bytes){
  if(!Number.isFinite(bytes)||bytes<0)return '';
  if(bytes<1024)return bytes+' B';
  if(bytes<1024*1024)return (bytes/1024).toFixed(bytes<10240?1:0)+' KB';
  return (bytes/(1024*1024)).toFixed(1)+' MB';
}

function previewUsesBlobTransport(){
  return typeof Tatai!=='undefined'&&!!Tatai?.net?.transport&&Tatai.net.transport.name!=='direct';
}

function previewIsRelayShell(){
  return typeof Tatai!=='undefined'&&(Boolean(Tatai?.shell)||Tatai?.relay?.mode==='relay'||Tatai?.net?.isRelay===true);
}

function revokePreviewBlobs(){
  document.querySelector?.('.file-preview-sheet')?.classList?.remove?.('is-html-fullscreen');
  if(previewAssetMsgHandler&&typeof window!=='undefined'){
    try{window.removeEventListener('message',previewAssetMsgHandler)}catch{}
    previewAssetMsgHandler=null;
  }
  while(previewBlobUrls.length){
    const url=previewBlobUrls.pop();
    try{URL.revokeObjectURL(url)}catch{}
  }
}

async function fetchPreviewBlobUrl(rawPath,signal){
  const response=await Tatai.net.request(rawPath,{cache:'no-store',...(signal?{signal}:{})});
  if(!response.ok)throw Error('无法读取文件（HTTP '+response.status+'）');
  const blob=await response.blob();
  return URL.createObjectURL(blob);
}

async function triggerPreviewDownload(rawPath,filename){
  if(!rawPath||typeof URL?.createObjectURL!=='function')return;
  try{
    const blobUrl=await fetchPreviewBlobUrl(rawPath,previewAbort?.signal);
    previewBlobUrls.push(blobUrl);
    const a=document.createElement('a');
    a.href=blobUrl;
    a.setAttribute('download',filename||'file');
    a.click?.();
  }catch{}
}

function configurePreviewDownloadLink(linkEl,downloadUrl,filename){
  if(!linkEl)return;
  if(!downloadUrl){
    linkEl.hidden=true;
    linkEl.removeAttribute('href');
    delete linkEl.dataset.relayDownload;
    delete linkEl.dataset.relayDownloadName;
    return;
  }
  linkEl.hidden=false;
  if(previewUsesBlobTransport()){
    linkEl.href='#';
    linkEl.removeAttribute('download');
    linkEl.dataset.relayDownload=downloadUrl;
    linkEl.dataset.relayDownloadName=filename||'file';
  }else{
    linkEl.href=boardPath(downloadUrl);
    linkEl.setAttribute('download',filename||'file');
    delete linkEl.dataset.relayDownload;
    delete linkEl.dataset.relayDownloadName;
  }
}

function configurePreviewCopyContent(data){
  const btn=$('file-preview-copy-content');
  if(!btn)return;
  clearTimeout(btn.resetTimer);
  btn.disabled=false;
  delete btn.dataset.copiedState;
  btn.textContent=uiText('filePreview.copyContent','复制全文');
  btn.hidden=!(data&&(data.kind==='text'||data.kind==='markdown'||data.kind==='html')&&typeof data.content==='string');
}

async function copyPreviewContent(){
  const btn=$('file-preview-copy-content'),cur=previewCurrent?.data;
  if(!btn||!cur||(cur.kind!=='text'&&cur.kind!=='markdown'&&cur.kind!=='html')||typeof copyText!=='function')return false;
  const resetAfter=()=>{
    clearTimeout(btn.resetTimer);
    btn.resetTimer=setTimeout(()=>{
      delete btn.dataset.copiedState;
      btn.textContent=uiText('filePreview.copyContent','复制全文');
    },1600);
  };
  const fullUrl=cur.raw_url||cur.download_url;
  if(cur.truncated===true&&fullUrl&&typeof cur._fullContent!=='string'){
    if(btn.disabled)return false;
    clearTimeout(btn.resetTimer);
    btn.disabled=true;
    delete btn.dataset.copiedState;
    btn.textContent=uiText('filePreview.copyingFull','读取全文中…');
    try{
      const resp=await Tatai.net.request(fullUrl,{cache:'no-store',...(previewAbort?.signal?{signal:previewAbort.signal}:{})});
      if(!resp.ok)throw Error('无法读取全文（HTTP '+resp.status+'）');
      const fullText=await resp.text();
      if(!filePreviewOpen||previewCurrent?.data!==cur)return false;
      cur._fullContent=fullText;
      btn.disabled=false;
      const ok=await copyText(fullText);
      if(!filePreviewOpen||previewCurrent?.data!==cur)return false;
      if(ok){
        btn.textContent=uiText('filePreview.copiedContent','已复制全文');
        btn.dataset.copiedState='ok';
        resetAfter();
      }else{
        delete btn.dataset.copiedState;
        btn.textContent=uiText('filePreview.tapToFinishCopy','点此完成复制');
      }
      return ok;
    }catch(err){
      if(!filePreviewOpen||previewCurrent?.data!==cur)return false;
      btn.disabled=false;
      btn.textContent=uiText('filePreview.copyFailed','复制失败');
      btn.dataset.copiedState='err';
      resetAfter();
      return false;
    }
  }
  const text=typeof cur._fullContent==='string'?cur._fullContent:String(cur.content??'');
  const ok=await copyText(text);
  if(!filePreviewOpen||previewCurrent?.data!==cur)return false;
  btn.textContent=ok?uiText('filePreview.copiedContent','已复制全文'):uiText('filePreview.copyFailed','复制失败');
  btn.dataset.copiedState=ok?'ok':'err';
  resetAfter();
  return ok;
}

function renderFilePreview(data,sid){
  revokePreviewBlobs();
  const titleEl=$('file-preview-title'),pathEl=$('file-preview-path'),dl=$('file-preview-download'),body=$('file-preview-body'),back=$('file-preview-back');
  const anchor=data.line_start?(':'+data.line_start+(data.line_end&&data.line_end!==data.line_start?'-'+data.line_end:'')):'';
  if(titleEl)titleEl.textContent=(data.kind==='directory'?'📁 ':'')+(data.name||'文件预览');
  if(pathEl){pathEl.textContent=(data.path||'')+anchor;pathEl.title=(data.path||'')+anchor}
  if(back)back.title=previewStack.length?'返回上一级预览':'关闭预览';
  configurePreviewDownloadLink(dl,data.kind!=='directory'?data.download_url:null,data.name);
  configurePreviewCopyContent(data);
  if(!body)return;
  body.replaceChildren();
  if(data.kind==='markdown'){
    if(data.truncated){const n=document.createElement('div');n.className='preview-notice';n.textContent='文件较大，仅展示前 1 MB 内容，可点击右上角下载完整文件。';body.append(n)}
    const wrap=document.createElement('div');wrap.className='preview-markdown markdown';
    renderMarkdown(wrap,data.content||'',[],{inPreview:true,previewBase:data.dir||'',sessionId:sid});
    body.append(wrap);
    return;
  }
  if(data.kind==='directory'){
    const entries=Array.isArray(data.entries)?data.entries:[];
    const parentDir=typeof data.parent_dir==='string'&&data.parent_dir.trim()?data.parent_dir.trim():'';
    if(data.truncated){const n=document.createElement('div');n.className='preview-notice';n.textContent='目录内容较多，仅显示前 '+entries.length+' 项（共 '+data.total+' 项）。';body.append(n)}
    const makeParentRow=()=>{
      const row=document.createElement('button');row.type='button';row.className='preview-dir-row preview-dir-parent';row.title=parentDir;
      const icon=document.createElement('span');icon.textContent='⤴';
      const name=document.createElement('span');name.className='preview-dir-name';name.textContent='..（返回上级目录）';
      const meta=document.createElement('span');meta.className='preview-dir-meta';meta.textContent=parentDir;
      row.append(icon,name,meta);
      row.addEventListener('click',()=>openFilePreview(parentDir,{sessionId:sid,push:true}));
      return row;
    };
    if(!entries.length){
      if(parentDir){
        const listWrap=document.createElement('div');listWrap.className='preview-dir-list';
        listWrap.append(makeParentRow());
        body.append(listWrap);
      }
      const e=document.createElement('div');e.className='preview-loading';e.textContent='这个文件夹是空的。';body.append(e);
      return;
    }
    const images=entries.filter(item=>item.is_image&&item.raw_url);
    if(images.length){
      const gallery=document.createElement('div');gallery.className='preview-gallery';
      const thumbItems=[];
      for(const item of images){
        const card=document.createElement('button');card.type='button';card.className='preview-thumb';card.title=item.name;
        const img=document.createElement('img');img.alt=item.name;img.decoding='async';
        const cap=document.createElement('span');cap.className='preview-thumb-name';cap.textContent=item.name;
        card.append(img,cap);
        if(typeof attachManagedImage==='function')attachManagedImage(img,card,item.raw_url,{lazy:true});
        else{img.loading='lazy';Tatai.net.image(item.raw_url,url=>{img.src=url})}
        thumbItems.push({item,img});
        card.addEventListener('click',()=>{
          const openWithGallery=shownUrl=>{
            const list=[];
            let clickedIdx=0;
            for(const entry of thumbItems){
              const u=entry.img===img?shownUrl:(entry.img.currentSrc||entry.img.src);
              if(!u)continue;
              if(entry.img===img)clickedIdx=list.length;
              list.push({src:u,alt:entry.item.name||'图片'});
            }
            openLightbox(shownUrl,item.name,list.length>1?list:null,clickedIdx,{swipe:false});
          };
          const shown=img.currentSrc||img.src;
          if(shown)openWithGallery(shown);
          else Tatai.net.image(item.raw_url,url=>openWithGallery(url));
        });
        gallery.append(card);
      }
      body.append(gallery);
    }
    const listWrap=document.createElement('div');listWrap.className='preview-dir-list';
    if(parentDir)listWrap.append(makeParentRow());
    for(const item of entries){
      const row=document.createElement('button');row.type='button';row.className='preview-dir-row';row.title=item.path;
      const icon=document.createElement('span');icon.textContent=item.is_dir?'📁':item.is_image?'🖼️':'📄';
      const name=document.createElement('span');name.className='preview-dir-name';name.textContent=item.name;
      const meta=document.createElement('span');meta.className='preview-dir-meta';meta.textContent=item.is_dir?'目录':formatByteSize(item.size);
      row.append(icon,name,meta);
      row.addEventListener('click',()=>openFilePreview(item.path,{base:data.path,sessionId:sid,push:true}));
      listWrap.append(row);
    }
    body.append(listWrap);
    return;
  }
  if(data.kind==='image'){
    const wrap=document.createElement('div');wrap.className='preview-image-wrap';
    const img=document.createElement('img');img.alt=data.name||'图片';img.decoding='async';
    if(typeof attachManagedImage==='function')attachManagedImage(img,wrap,data.raw_url,{lazy:false});
    else Tatai.net.image(data.raw_url,url=>{img.src=url});
    img.addEventListener('click',()=>{
      const shown=img.currentSrc||img.src;
      if(shown)openLightbox(shown,data.name||'图片');
      else Tatai.net.image(data.raw_url,url=>openLightbox(url,data.name||'图片'));
    });
    const meta=document.createElement('div');meta.className='preview-dir-meta';meta.textContent=(data.name||'')+(Number.isFinite(data.size)?' · '+formatByteSize(data.size):'')+' · 点击图片放大查看';
    wrap.append(img,meta);body.append(wrap);
    return;
  }
  if(data.kind==='pdf'){
    const signal=previewAbort?.signal;
    if(previewIsRelayShell()){
      // Strict-CSP relay shell has `default-src 'none'` (no `frame-src`), so never insert an <iframe>.
      const card=document.createElement('div');card.className='preview-pdf-card';
      const head=document.createElement('div');head.className='preview-pdf-card-head';
      const icon=document.createElement('span');icon.className='preview-pdf-icon';icon.textContent='📄';
      const info=document.createElement('div');
      const nameEl=document.createElement('h3');nameEl.className='preview-pdf-card-title';nameEl.textContent=data.name||'PDF 文档';
      const metaEl=document.createElement('div');metaEl.className='preview-pdf-card-meta';metaEl.textContent='PDF 文档'+(Number.isFinite(data.size)?' · '+formatByteSize(data.size):'');
      info.append(nameEl,metaEl);
      head.append(icon,info);
      const noteEl=document.createElement('p');noteEl.className='preview-pdf-card-note';noteEl.textContent='端到端加密远程模式下不内嵌 PDF 框，点击下方按钮在新标签页安全查看或下载到本地。';
      const actions=document.createElement('div');actions.className='preview-pdf-card-actions';
      const openLink=document.createElement('a');openLink.className='preview-pdf-primary';openLink.target='_blank';openLink.rel='noopener noreferrer';openLink.textContent='在新标签页打开 PDF ↗';openLink.hidden=true;
      const statusEl=document.createElement('span');statusEl.className='preview-pdf-card-meta';statusEl.textContent='正在通过加密通道加载 PDF…';
      actions.append(openLink);
      if(data.download_url){
        const dlBtn=document.createElement('button');dlBtn.type='button';dlBtn.className='subtle-button';dlBtn.textContent='下载 PDF';
        dlBtn.addEventListener('click',event=>{
          event.preventDefault();
          triggerPreviewDownload(data.download_url,data.name||'document.pdf');
        });
        actions.append(dlBtn);
      }
      actions.append(statusEl);
      card.append(head,noteEl,actions);
      body.append(card);
      fetchPreviewBlobUrl(data.raw_url,signal).then(blobUrl=>{
        if(!filePreviewOpen||previewCurrent?.data!==data||signal?.aborted){
          try{URL.revokeObjectURL(blobUrl)}catch{}
          return;
        }
        previewBlobUrls.push(blobUrl);
        openLink.href=blobUrl;openLink.hidden=false;
        statusEl.remove?.();
      }).catch(err=>{
        if(err?.name==='AbortError'||!filePreviewOpen||previewCurrent?.data!==data)return;
        statusEl.textContent=err?.message||'无法加载 PDF 文件';
      });
      return;
    }
    const wrap=document.createElement('div');wrap.className='preview-pdf-wrap';
    const bar=document.createElement('div');bar.className='preview-pdf-bar';
    const openLink=document.createElement('a');openLink.className='subtle-button';openLink.target='_blank';openLink.rel='noopener noreferrer';openLink.textContent='在新标签页打开 PDF ↗';
    const hint=document.createElement('span');hint.textContent=formatByteSize(data.size);
    bar.append(openLink,hint);
    const frame=document.createElement('iframe');frame.className='preview-pdf-frame';frame.title=data.name||'PDF 预览';
    wrap.append(bar,frame);body.append(wrap);
    if(previewUsesBlobTransport()||typeof URL?.createObjectURL==='function'){
      openLink.hidden=true;
      const statusEl=document.createElement('span');statusEl.textContent='正在加载 PDF…';
      bar.append(statusEl);
      fetchPreviewBlobUrl(data.raw_url,signal).then(blobUrl=>{
        if(!filePreviewOpen||previewCurrent?.data!==data||signal?.aborted){
          try{URL.revokeObjectURL(blobUrl)}catch{}
          return;
        }
        previewBlobUrls.push(blobUrl);
        openLink.href=blobUrl;openLink.hidden=false;
        frame.src=blobUrl;
        statusEl.remove?.();
      }).catch(err=>{
        if(err?.name==='AbortError'||!filePreviewOpen||previewCurrent?.data!==data)return;
        statusEl.textContent=err?.message||'无法加载 PDF 预览';
      });
    }else{
      const rawUrl=boardPath(data.raw_url);
      openLink.href=rawUrl;
      frame.src=rawUrl;
    }
    return;
  }
  if(data.kind==='html'){
    const signal=previewAbort?.signal;
    const wrap=document.createElement('div');wrap.className='preview-html-wrap';
    const bar=document.createElement('div');bar.className='preview-html-bar';
    const modeSeg=document.createElement('div');modeSeg.className='preview-html-seg';modeSeg.setAttribute('role','tablist');
    const previewTab=document.createElement('button');previewTab.type='button';previewTab.className='preview-html-tab';previewTab.textContent='页面预览';
    const sourceTab=document.createElement('button');sourceTab.type='button';sourceTab.className='preview-html-tab';sourceTab.textContent='源码';
    modeSeg.append(previewTab,sourceTab);

    const vpSeg=document.createElement('div');vpSeg.className='preview-html-seg';
    const vpAuto=document.createElement('button');vpAuto.type='button';vpAuto.className='preview-html-tab is-active';vpAuto.textContent='自适应';
    const vpMobile=document.createElement('button');vpMobile.type='button';vpMobile.className='preview-html-tab';vpMobile.textContent='手机 390px';
    vpSeg.append(vpAuto,vpMobile);

    const fsBtn=document.createElement('button');fsBtn.type='button';fsBtn.className='subtle-button';fsBtn.textContent='全屏预览';
    const hint=document.createElement('span');hint.className='preview-html-meta';hint.textContent=formatByteSize(data.size);
    bar.append(modeSeg,vpSeg,fsBtn,hint);

    const stage=document.createElement('div');stage.className='preview-html-stage';
    const frame=document.createElement('iframe');
    frame.className='preview-html-frame';
    frame.title=data.name||'HTML 预览';
    frame.setAttribute('sandbox','allow-scripts allow-forms allow-modals allow-popups');
    const htmlSource=typeof data.bundled_html==='string'&&data.bundled_html?data.bundled_html:String(data.content||'');
    stage.append(frame);

    const baseDir=data.dir||(typeof data.path==='string'&&data.path.includes('/')?data.path.slice(0,data.path.lastIndexOf('/')):'');
    const assetCache=new Map();
    if(typeof window!=='undefined'){
      let renderedIntoFrame=false;
      const sendHtmlToFrame=()=>{
        if(renderedIntoFrame)return;
        renderedIntoFrame=true;
        try{frame.contentWindow?.postMessage({type:'tower-preview-render',html:htmlSource},'*')}catch{}
      };
      const onAssetMessage=async event=>{
        if(!filePreviewOpen||previewCurrent?.data!==data||signal?.aborted||event.source!==frame.contentWindow)return;
        const msg=event.data;
        if(!msg)return;
        if(msg.type==='tower-preview-ready'){sendHtmlToFrame();return}
        if(msg.type!=='tower-preview-asset'||!msg.path||typeof msg.path!=='string'||!sid)return;
        const reqId=msg.reqId,relPath=msg.path.trim();
        if(!relPath||relPath.length>1024)return;
        let pending=assetCache.get(relPath);
        if(!pending){
          const rawUrl='/api/sessions/'+encodeURIComponent(sid)+'/file-raw?path='+encodeURIComponent(relPath)+(baseDir?'&base='+encodeURIComponent(baseDir):'');
          pending=(async()=>{
            const resp=await Tatai.net.request(rawUrl,{cache:'no-store',...(signal?{signal}:{})});
            if(!resp.ok)return null;
            const blob=await resp.blob();
            return new Promise(resolve=>{
              const reader=new FileReader();
              reader.onload=()=>resolve(typeof reader.result==='string'?reader.result:null);
              reader.onerror=reader.onabort=()=>resolve(null);
              reader.readAsDataURL(blob);
            });
          })().catch(()=>null).then(dataUrl=>{
            if(!dataUrl)assetCache.delete(relPath);
            return dataUrl;
          });
          assetCache.set(relPath,pending);
        }
        const dataUrl=await pending;
        if(previewAssetMsgHandler!==onAssetMessage||signal?.aborted||event.source!==frame.contentWindow)return;
        try{event.source.postMessage({type:'tower-preview-asset-reply',reqId,dataUrl:dataUrl||''},'*')}catch{}
      };
      previewAssetMsgHandler=onAssetMessage;
      window.addEventListener('message',onAssetMessage);
      frame.addEventListener('load',()=>{setTimeout(sendHtmlToFrame,30)});
      const baseMeta=document.querySelector?.('meta[name="board-base-path"]')?.getAttribute?.('content')||'';
      const cleanBase=baseMeta.replace(/\/+$/,'');
      frame.src=(cleanBase?cleanBase:'')+'/preview-frame.html';
    }else{
      frame.srcdoc=htmlSource;
    }

    const sheetEl=document.querySelector?.('.file-preview-sheet');
    fsBtn.addEventListener('click',()=>{
      if(!sheetEl)return;
      const on=sheetEl.classList.toggle('is-html-fullscreen');
      fsBtn.textContent=on?'退出全屏':'全屏预览';
    });

    const sourceWrap=document.createElement('div');sourceWrap.className='preview-html-source';sourceWrap.hidden=true;
    if(data.truncated){const n=document.createElement('div');n.className='preview-notice';n.textContent='文件较大，仅展示前 1 MB 内容，可点击右上角下载完整文件。';sourceWrap.append(n)}
    const codeBox=document.createElement('div');codeBox.className='preview-code';
    const lines=String(data.content||'').split(/\r?\n/);
    const start=Number.isInteger(data.line_start)?data.line_start:null,end=Number.isInteger(data.line_end)?data.line_end:start;
    let firstHighlight=null;
    for(let i=0;i<lines.length;i++){
      const num=i+1,row=document.createElement('div');
      const hi=start!==null&&num>=start&&num<=end;
      row.className='preview-code-line'+(hi?' is-highlighted':'');row.dataset.line=String(num);
      const no=document.createElement('span');no.className='preview-line-no';no.textContent=String(num);
      const txt=document.createElement('span');txt.className='preview-line-text';txt.textContent=lines[i];
      row.append(no,txt);codeBox.append(row);
      if(hi&&!firstHighlight)firstHighlight=row;
    }
    sourceWrap.append(codeBox);

    const setMode=mode=>{
      const showPreview=mode==='preview';
      previewTab.classList.toggle('is-active',showPreview);
      sourceTab.classList.toggle('is-active',!showPreview);
      previewTab.setAttribute('aria-selected',String(showPreview));
      sourceTab.setAttribute('aria-selected',String(!showPreview));
      stage.hidden=!showPreview;
      vpSeg.hidden=!showPreview;
      sourceWrap.hidden=showPreview;
      if(!showPreview&&firstHighlight)firstHighlight.scrollIntoView?.({block:'center'});
    };
    const setViewport=mobile=>{
      vpAuto.classList.toggle('is-active',!mobile);
      vpMobile.classList.toggle('is-active',mobile);
      stage.classList.toggle('is-mobile-viewport',mobile);
    };
    previewTab.addEventListener('click',()=>setMode('preview'));
    sourceTab.addEventListener('click',()=>setMode('source'));
    vpAuto.addEventListener('click',()=>setViewport(false));
    vpMobile.addEventListener('click',()=>setViewport(true));
    setMode(start!==null?'source':'preview');

    wrap.append(bar,stage,sourceWrap);
    body.append(wrap);
    return;
  }
  if(data.kind==='text'){
    if(data.truncated){const n=document.createElement('div');n.className='preview-notice';n.textContent='文件较大，仅展示前 512 KB 内容，可点击右上角下载完整文件。';body.append(n)}
    const codeBox=document.createElement('div');codeBox.className='preview-code';
    const lines=String(data.content||'').split(/\r?\n/);
    const start=Number.isInteger(data.line_start)?data.line_start:null,end=Number.isInteger(data.line_end)?data.line_end:start;
    let firstHighlight=null;
    for(let i=0;i<lines.length;i++){
      const num=i+1,row=document.createElement('div');
      const hi=start!==null&&num>=start&&num<=end;
      row.className='preview-code-line'+(hi?' is-highlighted':'');row.dataset.line=String(num);
      const no=document.createElement('span');no.className='preview-line-no';no.textContent=String(num);
      const txt=document.createElement('span');txt.className='preview-line-text';txt.textContent=lines[i];
      row.append(no,txt);codeBox.append(row);
      if(hi&&!firstHighlight)firstHighlight=row;
    }
    body.append(codeBox);
    if(firstHighlight)firstHighlight.scrollIntoView?.({block:'center'});
    return;
  }
  const bin=document.createElement('div');bin.className='preview-binary';
  const strong=document.createElement('strong');strong.textContent=data.name||'二进制文件';
  const p=document.createElement('p');p.textContent='暂不支持在线预览此文件'+(Number.isFinite(data.size)?'（'+formatByteSize(data.size)+'）':'')+'。';
  bin.append(strong,p);
  if(data.download_url){
    const a=document.createElement('a');a.className='send';a.textContent='下载文件';
    configurePreviewDownloadLink(a,data.download_url,data.name);
    if(a.dataset.relayDownload){
      a.addEventListener('click',event=>{
        event.preventDefault();
        event.stopPropagation();
        triggerPreviewDownload(a.dataset.relayDownload,a.dataset.relayDownloadName);
      });
    }
    bin.append(a);
  }
  body.append(bin);
}

async function openFilePreview(rawRef,opts={}){
  const sid=opts.sessionId||(typeof selected!=='undefined'?selected:null);
  if(!sid||!rawRef)return null;
  if(opts.push&&previewCurrent)previewStack.push(previewCurrent);
  else if(!opts.fromBack&&!opts.push)previewStack=[];
  revokePreviewBlobs();
  const modal=$('file-preview-modal'),body=$('file-preview-body'),wasOpen=filePreviewOpen;
  filePreviewOpen=true;
  if(modal)modal.hidden=false;
  if(!wasOpen&&!draft&&!history.state?.sbFilePreview)history.pushState({...(history.state||{}),sbFilePreview:true},'',location.pathname+location.search);
  const displayRef=(typeof formatFileUri==='function'?formatFileUri(rawRef):null)||rawRef;
  const titleEl=$('file-preview-title'),pathEl=$('file-preview-path'),dl=$('file-preview-download');
  if(titleEl)titleEl.textContent=displayRef.split('/').filter(Boolean).pop()||'文件预览';
  if(pathEl){pathEl.textContent=displayRef;pathEl.title=displayRef}
  configurePreviewDownloadLink(dl,null,null);
  configurePreviewCopyContent(null);
  if(body){const loading=document.createElement('div');loading.className='preview-loading';loading.textContent='正在读取预览…';body.replaceChildren(loading)}
  previewAbort?.abort?.();
  const controller=typeof AbortController==='function'?new AbortController():null;
  previewAbort=controller;
  const url='/api/sessions/'+encodeURIComponent(sid)+'/file?path='+encodeURIComponent(rawRef)+(opts.base?'&base='+encodeURIComponent(opts.base):'');
  try{
    const response=await Tatai.net.request(url,{cache:'no-store',...(controller?{signal:controller.signal}:{})});
    const data=await readJson(response);
    if(previewAbort!==controller||!filePreviewOpen)return null;
    if(!response.ok)throw Error(data?.error||('无法预览文件（HTTP '+response.status+'）'));
    previewCurrent={ref:rawRef,base:opts.base||'',sessionId:sid,data};
    renderFilePreview(data,sid);
    return data;
  }catch(err){
    if(err?.name==='AbortError'||previewAbort!==controller||!filePreviewOpen)return null;
    configurePreviewCopyContent(null);
    if(body){const box=document.createElement('div');box.className='preview-error';box.textContent=err?.message||'无法加载文件预览';body.replaceChildren(box)}
    return null;
  }
}

function filePreviewBack(){
  if(previewStack.length){
    const prev=previewStack.pop();
    return openFilePreview(prev.ref,{base:prev.base,sessionId:prev.sessionId,fromBack:true});
  }
  closeFilePreview();
}

function closeFilePreview(fromHistory=false){
  if(!filePreviewOpen)return;
  filePreviewOpen=false;previewStack=[];previewCurrent=null;
  previewAbort?.abort?.();previewAbort=null;
  revokePreviewBlobs();
  const modal=$('file-preview-modal');if(modal)modal.hidden=true;
  const body=$('file-preview-body');if(body)body.replaceChildren();
  configurePreviewDownloadLink($('file-preview-download'),null,null);
  configurePreviewCopyContent(null);
  if(!fromHistory&&history.state?.sbFilePreview&&history.length>1)history.back();
}
