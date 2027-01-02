// In-web file and folder preview modal.

let filePreviewOpen=false,previewStack=[],previewCurrent=null,previewAbort=null,previewBlobUrls=[],previewAssetMsgHandler=null,previewCleanupFns=[];

const previewDownloads=new WeakMap();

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
  while(previewCleanupFns.length){
    const fn=previewCleanupFns.pop();
    try{fn()}catch{}
  }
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

async function triggerPreviewDownload(rawPath,filename,control=$('file-preview-download')){
  if(!rawPath||typeof URL?.createObjectURL!=='function')return;
  if(control&&previewDownloads.has(control))return;
  const source=previewAbort;
  const download={label:control?.textContent,disabled:control?.disabled};
  if(control){
    previewDownloads.set(control,download);
    control.disabled=true;
    control.setAttribute('aria-disabled','true');
    control.setAttribute('aria-busy','true');
    control.classList?.add('is-action-busy');
    control.textContent='下载中…'
  }
  try{
    const blobUrl=await fetchPreviewBlobUrl(rawPath,source?.signal);
    if(previewAbort!==source||source?.signal.aborted){
      URL.revokeObjectURL(blobUrl);
      return
    }
    previewBlobUrls.push(blobUrl);
    const link=document.createElement('a');
    link.href=blobUrl;
    link.setAttribute('download',filename||'file');
    link.click?.()
  }catch(error){
    if(previewAbort===source&&!source?.signal.aborted){
      const message=error?.message||'下载失败，请重试';
      const toast=globalThis.Tatai?.toast;
      if(toast?.show)toast.show(message,'error');
      else if(control?.parentElement){
        const feedback=document.createElement('span');
        feedback.className='preview-error';
        feedback.setAttribute('role','alert');
        feedback.textContent=message;
        control.parentElement.append(feedback)
      }
    }
  }finally{
    if(control&&previewDownloads.get(control)===download)resetPreviewDownloadControl(control)
  }
}

function resetPreviewDownloadControl(control){
  const previous=previewDownloads.get(control);
  if(!previous)return;
  previewDownloads.delete(control);
  control.disabled=previous.disabled;
  control.removeAttribute('aria-disabled');
  control.removeAttribute('aria-busy');
  control.classList?.remove('is-action-busy');
  control.textContent=previous.label
}

function configurePreviewDownloadLink(linkEl,downloadUrl,filename){
  if(!linkEl)return;
  resetPreviewDownloadControl(linkEl);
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
  btn.hidden=!(data&&(data.kind==='text'||data.kind==='markdown'||data.kind==='html'||data.kind==='pptx')&&typeof data.content==='string'&&data.content.length>0);
}

async function copyPreviewContent(){
  const btn=$('file-preview-copy-content'),cur=previewCurrent?.data;
  if(!btn||!cur||(cur.kind!=='text'&&cur.kind!=='markdown'&&cur.kind!=='html'&&cur.kind!=='pptx')||typeof copyText!=='function')return false;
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

const PPT_CLIP_PATHS={
  triangle:'polygon(50% 0%, 0% 100%, 100% 100%)',
  rtTriangle:'polygon(0% 0%, 0% 100%, 100% 100%)',
  diamond:'polygon(50% 0%, 100% 50%, 50% 100%, 0% 50%)',
  parallelogram:'polygon(18% 0%, 100% 0%, 82% 100%, 0% 100%)',
  trapezoid:'polygon(15% 0%, 85% 0%, 100% 100%, 0% 100%)',
  pentagon:'polygon(50% 0%, 100% 38%, 82% 100%, 18% 100%, 0% 38%)',
  hexagon:'polygon(25% 0%, 75% 0%, 100% 50%, 75% 100%, 25% 100%, 0% 50%)',
  chevron:'polygon(0% 0%, 75% 0%, 100% 50%, 75% 100%, 0% 100%, 25% 50%)',
  homePlate:'polygon(0% 0%, 75% 0%, 100% 50%, 75% 100%, 0% 100%)',
  rightArrow:'polygon(0% 25%, 65% 25%, 65% 0%, 100% 50%, 65% 100%, 65% 75%, 0% 75%)',
  leftArrow:'polygon(35% 0%, 35% 25%, 100% 25%, 100% 75%, 35% 75%, 35% 100%, 0% 50%)',
  upArrow:'polygon(50% 0%, 100% 35%, 75% 35%, 75% 100%, 25% 100%, 25% 35%, 0% 35%)',
  downArrow:'polygon(25% 0%, 75% 0%, 75% 65%, 100% 65%, 50% 100%, 0% 65%, 25% 65%)',
  star5:'polygon(50% 0%, 61% 35%, 98% 35%, 68% 57%, 79% 91%, 50% 70%, 21% 91%, 32% 57%, 2% 35%, 39% 35%)'
};

function applyPptFill(el,fill,mediaMap){
  if(!el?.style||!fill)return;
  if(fill.type==='solid'&&fill.color){
    el.style.backgroundColor=fill.color;
  }else if(fill.type==='gradient'&&fill.css){
    el.style.backgroundImage=fill.css;
  }else if(fill.type==='image'&&fill.media&&mediaMap&&mediaMap[fill.media]){
    el.style.backgroundImage='url("'+mediaMap[fill.media]+'")';
    el.style.backgroundSize='cover';
    el.style.backgroundPosition='center';
  }
}

function renderPptTextBody(tx){
  if(!tx||!Array.isArray(tx.p)||!tx.p.length)return null;
  const wrap=document.createElement('div');
  wrap.className='preview-ppt-tx';
  if(wrap.style){
    wrap.style.justifyContent=tx.v==='ctr'?'center':tx.v==='b'?'flex-end':'flex-start';
    if(Array.isArray(tx.pad)&&tx.pad.length===4){
      wrap.style.padding=tx.pad.map(v=>v+'px').join(' ');
    }
    if(tx.wrap===false)wrap.style.whiteSpace='nowrap';
  }
  for(const p of tx.p){
    const pEl=document.createElement('div');
    pEl.className='preview-ppt-p';
    if(pEl.style){
      if(p.a==='ctr')pEl.style.textAlign='center';
      else if(p.a==='r')pEl.style.textAlign='right';
      else if(p.a==='just')pEl.style.textAlign='justify';
      if(p.lh!==undefined)pEl.style.lineHeight=String(p.lh);
      if(p.sb)pEl.style.marginTop=p.sb+'px';
      if(p.sa)pEl.style.marginBottom=p.sa+'px';
      if(p.ml)pEl.style.paddingLeft=p.ml+'px';
      if(p.in)pEl.style.textIndent=p.in+'px';
    }
    if(p.bu){
      const bu=document.createElement('span');
      bu.className='preview-ppt-bullet';
      bu.textContent=p.bu+' ';
      pEl.append(bu);
    }
    const runs=Array.isArray(p.r)?p.r:[];
    if(!runs.length){
      pEl.append(document.createElement('br'));
    }else{
      for(const r of runs){
        if(r.br){pEl.append(document.createElement('br'));continue}
        const sp=document.createElement('span');
        sp.className='preview-ppt-run';
        sp.textContent=String(r.t??'');
        if(sp.style){
          if(r.sz)sp.style.fontSize=r.sz+'px';
          if(r.b)sp.style.fontWeight='700';
          if(r.i)sp.style.fontStyle='italic';
          if(r.u||r.s)sp.style.textDecoration=[r.u?'underline':'',r.s?'line-through':''].filter(Boolean).join(' ');
          if(r.c)sp.style.color=r.c;
          if(r.hl){
            sp.style.backgroundColor=r.hl;
            sp.style.padding='0 2px';
            sp.style.borderRadius='2px';
          }
          if(r.ls)sp.style.letterSpacing=r.ls+'px';
          if(r.f)sp.style.fontFamily='"'+r.f.replace(/"/g,'')+'", -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif';
        }
        pEl.append(sp);
      }
    }
    wrap.append(pEl);
  }
  return wrap;
}

function renderPptSlideElement(slide,width,height,mediaMap){
  const frame=document.createElement('div');
  frame.className='preview-ppt-slide-frame';
  if(frame.style)frame.style.aspectRatio=width+' / '+height;

  const canvas=document.createElement('div');
  canvas.className='preview-ppt-canvas';
  if(canvas.style){
    canvas.style.width=width+'px';
    canvas.style.height=height+'px';
  }
  applyPptFill(canvas,slide?.bg,mediaMap);

  const items=Array.isArray(slide?.items)?slide.items:[];
  for(const item of items){
    if(item.k==='image'){
      const src=mediaMap&&item.media?mediaMap[item.media]:null;
      if(!src)continue;
      const img=document.createElement('img');
      img.className='preview-ppt-img';
      img.src=src;
      img.alt='';
      img.decoding='async';
      if(img.style){
        img.style.left=item.x+'px';
        img.style.top=item.y+'px';
        img.style.width=item.w+'px';
        img.style.height=item.h+'px';
        if(item.rot)img.style.transform='rotate('+item.rot+'deg)';
      }
      canvas.append(img);
      continue;
    }
    if(item.k==='table'){
      const wrap=document.createElement('div');
      wrap.className='preview-ppt-table-wrap';
      if(wrap.style){
        wrap.style.left=item.x+'px';
        wrap.style.top=item.y+'px';
        wrap.style.width=item.w+'px';
        wrap.style.height=item.h+'px';
      }
      const tbl=document.createElement('table');
      tbl.className='preview-ppt-table';
      if(Array.isArray(item.cols)&&item.cols.length){
        const cg=document.createElement('colgroup');
        for(const cw of item.cols){
          const col=document.createElement('col');
          if(col.style&&cw>0)col.style.width=cw+'px';
          cg.append(col);
        }
        tbl.append(cg);
      }
      const tbody=document.createElement('tbody');
      for(const row of (item.rows||[])){
        const tr=document.createElement('tr');
        if(tr.style&&row.h>0)tr.style.height=row.h+'px';
        for(const cell of (row.c||[])){
          const td=document.createElement('td');
          td.className='preview-ppt-td';
          if(cell.cs>1)td.colSpan=cell.cs;
          if(cell.rs>1)td.rowSpan=cell.rs;
          if(td.style){
            if(cell.bg){
              if(cell.bg.startsWith('linear-gradient'))td.style.backgroundImage=cell.bg;
              else td.style.backgroundColor=cell.bg;
            }
            td.style.verticalAlign=cell.v==='t'?'top':cell.v==='b'?'bottom':'middle';
            if(Array.isArray(cell.pad)&&cell.pad.length===4){
              td.style.padding=cell.pad.map(v=>v+'px').join(' ');
            }
            if(cell.bd){
              const sides={t:'borderTop',r:'borderRight',b:'borderBottom',l:'borderLeft'};
              for(const [k,prop] of Object.entries(sides)){
                const b=cell.bd[k];
                if(b)td.style[prop]=b.w+'px '+(b.s||'solid')+' '+b.c;
              }
            }
          }
          if(cell.tx){
            const txNode=renderPptTextBody(cell.tx);
            if(txNode){
              if(txNode.style)txNode.style.padding='0';
              td.append(txNode);
            }
          }
          tr.append(td);
        }
        tbody.append(tr);
      }
      tbl.append(tbody);
      wrap.append(tbl);
      canvas.append(wrap);
      continue;
    }
    if(item.k==='line'){
      const el=document.createElement('div');
      el.className='preview-ppt-line';
      const lw=Math.max(1,item.ln?.w||1);
      const lc=item.ln?.c||'#94A3B8';
      const ls=item.ln?.s||'solid';
      if(el.style){
        el.style.left=item.x+'px';
        el.style.top=item.y+'px';
        if(item.h<=2&&item.w>=item.h){
          el.style.width=Math.max(1,item.w)+'px';
          el.style.height=lw+'px';
          el.style.borderTop=lw+'px '+ls+' '+lc;
        }else if(item.w<=2&&item.h>item.w){
          el.style.width=lw+'px';
          el.style.height=Math.max(1,item.h)+'px';
          el.style.borderLeft=lw+'px '+ls+' '+lc;
        }else{
          el.style.width=Math.max(1,item.w)+'px';
          el.style.height=Math.max(1,item.h)+'px';
          if(typeof document.createElementNS==='function'){
            const svg=document.createElementNS('http://www.w3.org/2000/svg','svg');
            svg.setAttribute('viewBox','0 0 '+Math.max(1,item.w)+' '+Math.max(1,item.h));
            svg.setAttribute('width','100%');
            svg.setAttribute('height','100%');
            const ln=document.createElementNS('http://www.w3.org/2000/svg','line');
            ln.setAttribute('x1',item.fh?String(item.w):'0');
            ln.setAttribute('y1',item.fv?String(item.h):'0');
            ln.setAttribute('x2',item.fh?'0':String(item.w));
            ln.setAttribute('y2',item.fv?'0':String(item.h));
            ln.setAttribute('stroke',lc);
            ln.setAttribute('stroke-width',String(lw));
            if(ls==='dashed')ln.setAttribute('stroke-dasharray','6 4');
            else if(ls==='dotted')ln.setAttribute('stroke-dasharray','2 3');
            svg.append(ln);
            el.append(svg);
          }
        }
        if(item.rot)el.style.transform='rotate('+item.rot+'deg)';
      }
      canvas.append(el);
      continue;
    }
    // Generic shape
    const el=document.createElement('div');
    el.className='preview-ppt-shape';
    if(el.style){
      el.style.left=item.x+'px';
      el.style.top=item.y+'px';
      el.style.width=item.w+'px';
      el.style.height=item.h+'px';
      applyPptFill(el,item.fill,mediaMap);
      if(item.ln){
        el.style.borderWidth=item.ln.w+'px';
        el.style.borderStyle=item.ln.s||'solid';
        el.style.borderColor=item.ln.c;
      }
      if(item.g==='ellipse')el.style.borderRadius='50%';
      else if(item.rad)el.style.borderRadius=item.rad+'px';
      else if(item.g&&PPT_CLIP_PATHS[item.g])el.style.clipPath=PPT_CLIP_PATHS[item.g];
      const transforms=[];
      if(item.rot)transforms.push('rotate('+item.rot+'deg)');
      if(item.fh)transforms.push('scaleX(-1)');
      if(item.fv)transforms.push('scaleY(-1)');
      if(transforms.length)el.style.transform=transforms.join(' ');
    }
    if(item.tx){
      const txNode=renderPptTextBody(item.tx);
      if(txNode)el.append(txNode);
    }
    canvas.append(el);
  }

  frame.append(canvas);
  return {frame,canvas};
}

function bindPptScaler(entries,logicalWidth){
  const update=()=>{
    for(const entry of entries){
      const w=entry.frame.clientWidth||0;
      if(w>0&&entry.canvas.style){
        entry.canvas.style.transform='scale('+(w/logicalWidth)+')';
      }
    }
  };
  if(typeof ResizeObserver==='function'){
    const ro=new ResizeObserver(update);
    for(const entry of entries)ro.observe(entry.frame);
    previewCleanupFns.push(()=>ro.disconnect());
  }
  if(typeof requestAnimationFrame==='function')requestAnimationFrame(update);
  else update();
  return update;
}

function renderPptxPreview(body,data){
  const slides=Array.isArray(data.slides)?data.slides:[];
  const logicalW=Number(data.width)>0?Number(data.width):1280;
  const logicalH=Number(data.height)>0?Number(data.height):720;
  const mediaMap=data.media&&typeof data.media==='object'?data.media:{};
  const hasNotes=slides.some(s=>typeof s.notes==='string'&&s.notes.trim().length>0);

  if(!slides.length){
    const empty=document.createElement('div');empty.className='preview-loading';empty.textContent='未在 PPT 中找到可预览的幻灯片页面。';
    body.append(empty);
    return;
  }

  const wrap=document.createElement('div');wrap.className='preview-ppt-wrap';
  if(data.truncated){
    const n=document.createElement('div');n.className='preview-notice';
    n.textContent='PPT 页数较多，仅展示前 '+slides.length+' 页（共 '+data.total_slides+' 页），可点击右上角下载完整文件。';
    wrap.append(n);
  }

  const bar=document.createElement('div');bar.className='preview-ppt-bar';
  const modeSeg=document.createElement('div');modeSeg.className='preview-html-seg';modeSeg.setAttribute('role','tablist');
  const singleTab=document.createElement('button');singleTab.type='button';singleTab.className='preview-html-tab';singleTab.textContent='单页';
  const scrollTab=document.createElement('button');scrollTab.type='button';scrollTab.className='preview-html-tab';scrollTab.textContent='连滚';
  modeSeg.append(singleTab,scrollTab);

  const navWrap=document.createElement('div');navWrap.className='preview-ppt-nav';
  const prevBtn=document.createElement('button');prevBtn.type='button';prevBtn.className='subtle-button preview-ppt-nav-btn';prevBtn.textContent='‹ 上一页';
  const jumpSelect=document.createElement('select');jumpSelect.className='preview-ppt-jump';jumpSelect.setAttribute('aria-label','跳转幻灯片');
  slides.forEach((s,idx)=>{
    const opt=document.createElement('option');
    opt.value=String(idx);
    const label='P'+(s.index||idx+1)+' / '+slides.length+(s.title?' · '+s.title:'');
    opt.textContent=label;
    jumpSelect.append(opt);
  });
  const nextBtn=document.createElement('button');nextBtn.type='button';nextBtn.className='subtle-button preview-ppt-nav-btn';nextBtn.textContent='下一页 ›';
  navWrap.append(prevBtn,jumpSelect,nextBtn);

  let showNotes=false;
  let notesBtn=null;
  if(hasNotes){
    notesBtn=document.createElement('button');notesBtn.type='button';notesBtn.className='subtle-button preview-ppt-notes-toggle';notesBtn.textContent='备注';
    notesBtn.setAttribute('aria-pressed','false');
  }

  const fsBtn=document.createElement('button');fsBtn.type='button';fsBtn.className='subtle-button';fsBtn.textContent='全屏预览';
  const meta=document.createElement('span');meta.className='preview-html-meta';
  meta.textContent=slides.length+' 页'+(Number.isFinite(data.size)?' · '+formatByteSize(data.size):'');

  bar.append(modeSeg,navWrap);
  if(notesBtn)bar.append(notesBtn);
  bar.append(fsBtn,meta);

  // Single-slide stage + notes + thumbnail strip
  const singleStage=document.createElement('div');singleStage.className='preview-ppt-single';
  const stageBox=document.createElement('div');stageBox.className='preview-ppt-stage';
  const singleNotes=document.createElement('div');singleNotes.className='preview-ppt-notes';singleNotes.hidden=true;
  const strip=document.createElement('div');strip.className='preview-ppt-strip';
  singleStage.append(stageBox,singleNotes,strip);

  // Continuous scroll container
  const scrollWrap=document.createElement('div');scrollWrap.className='preview-ppt-scroll';scrollWrap.hidden=true;

  let activeIdx=0;
  let viewMode=(typeof window!=='undefined'&&window.innerWidth>0&&window.innerWidth<=640)?'scroll':'single';
  let singleScaleCleanup=null;
  let scrollRendered=false;
  let scrollUpdateScale=null;
  const thumbButtons=[];

  const renderSingleNotes=()=>{
    const slide=slides[activeIdx];
    const txt=(slide?.notes||'').trim();
    singleNotes.hidden=!(showNotes&&txt);
    if(!singleNotes.hidden){
      singleNotes.replaceChildren();
      const head=document.createElement('div');head.className='preview-ppt-notes-title';head.textContent='演讲者备注 · P'+(slide.index||activeIdx+1);
      const p=document.createElement('div');p.className='preview-ppt-notes-body';p.textContent=txt;
      singleNotes.append(head,p);
    }
  };

  const renderSingleSlide=idx=>{
    activeIdx=Math.max(0,Math.min(slides.length-1,idx));
    if(singleScaleCleanup){try{singleScaleCleanup()}catch{}singleScaleCleanup=null}
    const slide=slides[activeIdx];
    const built=renderPptSlideElement(slide,logicalW,logicalH,mediaMap);
    stageBox.replaceChildren(built.frame);
    const update=()=>{
      const w=built.frame.clientWidth||0;
      if(w>0&&built.canvas.style)built.canvas.style.transform='scale('+(w/logicalW)+')';
    };
    if(typeof ResizeObserver==='function'){
      const ro=new ResizeObserver(update);
      ro.observe(built.frame);
      singleScaleCleanup=()=>ro.disconnect();
      previewCleanupFns.push(singleScaleCleanup);
    }
    if(typeof requestAnimationFrame==='function')requestAnimationFrame(update);
    else update();

    jumpSelect.value=String(activeIdx);
    prevBtn.disabled=activeIdx<=0;
    nextBtn.disabled=activeIdx>=slides.length-1;
    thumbButtons.forEach((btn,i)=>{
      const on=i===activeIdx;
      btn.classList.toggle('is-active',on);
      btn.setAttribute('aria-current',on?'true':'false');
      if(on)btn.scrollIntoView?.({block:'nearest',inline:'center'});
    });
    renderSingleNotes();
  };

  // Build thumbnail strip (lightweight color swatch + page number + title)
  slides.forEach((slide,idx)=>{
    const btn=document.createElement('button');
    btn.type='button';
    btn.className='preview-ppt-thumb';
    btn.title='P'+(slide.index||idx+1)+(slide.title?' · '+slide.title:'');
    const swatch=document.createElement('span');
    swatch.className='preview-ppt-thumb-swatch';
    applyPptFill(swatch,slide.bg,mediaMap);
    const num=document.createElement('span');
    num.className='preview-ppt-thumb-num';
    num.textContent='P'+(slide.index||idx+1);
    const title=document.createElement('span');
    title.className='preview-ppt-thumb-title';
    title.textContent=slide.title||('第 '+(slide.index||idx+1)+' 页');
    swatch.append(num);
    btn.append(swatch,title);
    btn.addEventListener('click',()=>renderSingleSlide(idx));
    thumbButtons.push(btn);
    strip.append(btn);
  });

  const ensureScrollRendered=()=>{
    if(scrollRendered)return;
    scrollRendered=true;
    const entries=[];
    slides.forEach((slide,idx)=>{
      const card=document.createElement('div');
      card.className='preview-ppt-scroll-card';
      card.dataset.slideIndex=String(idx);
      const cap=document.createElement('div');
      cap.className='preview-ppt-scroll-head';
      const badge=document.createElement('span');badge.className='preview-ppt-page-badge';badge.textContent='P'+(slide.index||idx+1)+' / '+slides.length;
      const ttl=document.createElement('span');ttl.className='preview-ppt-scroll-title';ttl.textContent=slide.title||'';
      cap.append(badge,ttl);
      const built=renderPptSlideElement(slide,logicalW,logicalH,mediaMap);
      entries.push(built);
      card.append(cap,built.frame);
      const txt=(slide.notes||'').trim();
      if(txt){
        const nBox=document.createElement('div');nBox.className='preview-ppt-notes preview-ppt-scroll-notes';nBox.hidden=!showNotes;
        const nHead=document.createElement('div');nHead.className='preview-ppt-notes-title';nHead.textContent='演讲者备注';
        const nBody=document.createElement('div');nBody.className='preview-ppt-notes-body';nBody.textContent=txt;
        nBox.append(nHead,nBody);
        card.append(nBox);
      }
      scrollWrap.append(card);
    });
    scrollUpdateScale=bindPptScaler(entries,logicalW);
  };

  const setViewMode=mode=>{
    viewMode=mode==='scroll'?'scroll':'single';
    const isSingle=viewMode==='single';
    singleTab.classList.toggle('is-active',isSingle);
    scrollTab.classList.toggle('is-active',!isSingle);
    singleTab.setAttribute('aria-selected',String(isSingle));
    scrollTab.setAttribute('aria-selected',String(!isSingle));
    singleStage.hidden=!isSingle;
    scrollWrap.hidden=isSingle;
    prevBtn.hidden=!isSingle;
    nextBtn.hidden=!isSingle;
    if(isSingle){
      renderSingleSlide(activeIdx);
    }else{
      ensureScrollRendered();
      if(scrollUpdateScale){
        if(typeof requestAnimationFrame==='function')requestAnimationFrame(scrollUpdateScale);
        else scrollUpdateScale();
      }
    }
  };

  singleTab.addEventListener('click',()=>setViewMode('single'));
  scrollTab.addEventListener('click',()=>setViewMode('scroll'));
  prevBtn.addEventListener('click',()=>renderSingleSlide(activeIdx-1));
  nextBtn.addEventListener('click',()=>renderSingleSlide(activeIdx+1));
  jumpSelect.addEventListener('change',()=>{
    const target=Number(jumpSelect.value);
    if(!Number.isInteger(target))return;
    activeIdx=Math.max(0,Math.min(slides.length-1,target));
    if(viewMode==='single'){
      renderSingleSlide(activeIdx);
    }else{
      ensureScrollRendered();
      const card=scrollWrap.querySelector?.('[data-slide-index="'+activeIdx+'"]');
      card?.scrollIntoView?.({behavior:'smooth',block:'start'});
    }
  });

  if(notesBtn){
    notesBtn.addEventListener('click',()=>{
      showNotes=!showNotes;
      notesBtn.classList.toggle('is-active',showNotes);
      notesBtn.setAttribute('aria-pressed',String(showNotes));
      renderSingleNotes();
      scrollWrap.querySelectorAll?.('.preview-ppt-scroll-notes')?.forEach?.(el=>{el.hidden=!showNotes});
    });
  }

  const sheetEl=document.querySelector?.('.file-preview-sheet');
  fsBtn.addEventListener('click',()=>{
    if(!sheetEl)return;
    const on=sheetEl.classList.toggle('is-html-fullscreen');
    fsBtn.textContent=on?'退出全屏':'全屏预览';
    if(viewMode==='single')renderSingleSlide(activeIdx);
    else if(scrollUpdateScale&&typeof requestAnimationFrame==='function')requestAnimationFrame(scrollUpdateScale);
  });

  // Keyboard navigation in single-slide mode
  if(typeof window!=='undefined'&&typeof window.addEventListener==='function'){
    const onKeyDown=event=>{
      if(!filePreviewOpen||previewCurrent?.data!==data||viewMode!=='single')return;
      const tag=event.target?.tagName;
      if(tag==='INPUT'||tag==='TEXTAREA'||tag==='SELECT')return;
      if(event.key==='ArrowLeft'||event.key==='PageUp'){
        if(activeIdx>0){event.preventDefault();renderSingleSlide(activeIdx-1)}
      }else if(event.key==='ArrowRight'||event.key==='PageDown'||event.key===' '){
        if(activeIdx<slides.length-1){event.preventDefault();renderSingleSlide(activeIdx+1)}
      }
    };
    window.addEventListener('keydown',onKeyDown);
    previewCleanupFns.push(()=>window.removeEventListener('keydown',onKeyDown));
  }

  // Touch swipe navigation on single-slide stage
  let touchStartX=null,touchStartY=null;
  stageBox.addEventListener('touchstart',event=>{
    const t=event.touches?.[0];
    if(t){touchStartX=t.clientX;touchStartY=t.clientY}
  },{passive:true});
  stageBox.addEventListener('touchend',event=>{
    if(touchStartX===null)return;
    const t=event.changedTouches?.[0];
    const dx=t?t.clientX-touchStartX:0;
    const dy=t?t.clientY-touchStartY:0;
    touchStartX=null;touchStartY=null;
    if(Math.abs(dx)>44&&Math.abs(dx)>Math.abs(dy)*1.3){
      if(dx<0&&activeIdx<slides.length-1)renderSingleSlide(activeIdx+1);
      else if(dx>0&&activeIdx>0)renderSingleSlide(activeIdx-1);
    }
  },{passive:true});

  wrap.append(bar,singleStage,scrollWrap);
  body.append(wrap);
  setViewMode(viewMode);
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
      const icon=document.createElement('span');icon.textContent=item.is_dir?'📁':item.is_image?'🖼️':/\.(pptx|ppsx|potx)$/i.test(item.name||'')?'📽️':'📄';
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
          triggerPreviewDownload(data.download_url,data.name||'document.pdf',dlBtn);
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
  if(data.kind==='pptx'){
    renderPptxPreview(body,data);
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
    const assetCache=new Map(),subdocCache=new Map();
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
        if(msg.type==='tower-preview-navigate'&&msg.path&&typeof msg.path==='string'&&sid){
          const navPath=msg.path.trim();
          if(!navPath||navPath.length>1024)return;
          openFilePreview(navPath,{base:baseDir,sessionId:sid,push:true});
          return;
        }
        if(msg.type==='tower-preview-subdoc'&&msg.path&&typeof msg.path==='string'&&sid){
          const reqId=msg.reqId,relPath=msg.path.trim();
          if(!relPath||relPath.length>1024)return;
          let pending=subdocCache.get(relPath);
          if(!pending){
            const fileUrl='/api/sessions/'+encodeURIComponent(sid)+'/file?path='+encodeURIComponent(relPath)+(baseDir?'&base='+encodeURIComponent(baseDir):'');
            pending=(async()=>{
              const resp=await Tatai.net.request(fileUrl,{cache:'no-store',...(signal?{signal}:{})});
              if(!resp.ok)return null;
              const sub=await readJson(resp);
              if(!sub||sub.kind!=='html')return null;
              return typeof sub.bundled_html==='string'&&sub.bundled_html?sub.bundled_html:String(sub.content||'');
            })().catch(()=>null).then(html=>{
              if(!html)subdocCache.delete(relPath);
              return html;
            });
            subdocCache.set(relPath,pending);
          }
          const html=await pending;
          if(previewAssetMsgHandler!==onAssetMessage||signal?.aborted||event.source!==frame.contentWindow)return;
          try{event.source.postMessage({type:'tower-preview-subdoc-reply',reqId,html:html||''},'*')}catch{}
          return;
        }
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
  const p=document.createElement('p');p.textContent=data.preview_error||('暂不支持在线预览此文件'+(Number.isFinite(data.size)?'（'+formatByteSize(data.size)+'）':'')+'。');
  bin.append(strong,p);
  if(data.download_url){
    const a=document.createElement('a');a.className='send';a.textContent='下载文件';
    configurePreviewDownloadLink(a,data.download_url,data.name);
    if(a.dataset.relayDownload){
      a.addEventListener('click',event=>{
        event.preventDefault();
        event.stopPropagation();
        triggerPreviewDownload(a.dataset.relayDownload,a.dataset.relayDownloadName,a);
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
  previewCurrent=null;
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
    previewAbort?.abort?.();
    if(!prev.data)return openFilePreview(prev.ref,{base:prev.base,sessionId:prev.sessionId,fromBack:true});
    previewAbort=typeof AbortController==='function'?new AbortController():null;
    previewCurrent=prev;
    renderFilePreview(prev.data,prev.sessionId);
    return prev.data;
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
