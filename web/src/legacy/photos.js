// Photos waiting to be sent with the next message, with smart compression & background pre-upload.
const MAX_PENDING_PHOTOS=8;
const PHOTO_COMPRESS_MIN_BYTES=350*1024;
const PHOTO_COMPRESS_MAX_DIM=2048;
const PREUPLOAD_CONCURRENCY=4;
let preUploadActive=0;
const preUploadWaiters=[];
const pendingPhotoTiles=new WeakMap();
const recentDraftPhotoBlobs=new Map();
const recentSessionPhotoBlobs=new Map();

// Photos and videos share the existing attachment contract; only image bytes may reach IDB.
function normalizedMediaType(file){
  const raw=String(file?.type||'').split(';',1)[0].trim().toLowerCase();
  if(raw&&raw!=='application/octet-stream')return raw;
  const ext=String(file?.name||'').split('.').pop().toLowerCase();
  return {jpg:'image/jpeg',jpeg:'image/jpeg',png:'image/png',webp:'image/webp',gif:'image/gif',
    heic:'image/heic',heif:'image/heif',mp4:'video/mp4',mov:'video/quicktime',webm:'video/webm',m4v:'video/x-m4v'}[ext]||raw
}

function isVideoMedia(item){
  return item?.kind==='video'||String(item?.type||item?.file?.type||'').startsWith('video/')||/\.(?:mp4|mov|webm|m4v)(?:[?#]|$)/i.test(item?.url||item?.file?.name||'')
}

function mediaDurationLabel(duration){
  const seconds=Math.max(0,Math.round(Number(duration)||0));
  return Math.floor(seconds/60)+':'+String(seconds%60).padStart(2,'0')
}

function seedLocalUploadedMedia(path,blob,transportOverride=null){
  if(isVideoMedia({url:path,type:blob?.type})){
    if(!path?.startsWith('/api/'))return null;
    try{
      if(transportOverride?.videos?.seed)return transportOverride.videos.seed(path,blob);
      return Tatai.net?.seedVideo?.(path,blob)||null
    }catch(e){return null}
  }
  return seedLocalUploadedImage(path,blob,transportOverride)
}

function updatePhotoUploadProgress(photo,{loaded,total}){
  if(photo._removed)return;
  photo.uploadPercent=total>0?Math.min(100,Math.round(loaded*100/total)):null;
  const tile=pendingPhotoTiles.get(photo);
  const bar=tile?.querySelector?.('progress'),label=tile?.querySelector?.('.pending-photo-progress-label');
  if(bar){if(photo.uploadPercent===null)bar.removeAttribute('value');else bar.value=photo.uploadPercent}
  if(label)label.textContent=photo.uploadPercent===null?'正在上传…':photo.uploadPercent+'%';
  photo.onProgress?.({loaded,total})
}

let videoUploadActive=false;
const videoUploadWaiters=[];
async function withVideoUploadSlot(task){
  if(videoUploadActive)await new Promise(resolve=>videoUploadWaiters.push(resolve));
  else videoUploadActive=true;
  try{return await task()}finally{
    const next=videoUploadWaiters.shift();
    if(next)next();else videoUploadActive=false
  }
}

// Local extraction is best-effort and bounded. Never load a video from the timeline here.
let pendingVideoPreviewQueue=Promise.resolve();
function extractPendingVideoPreview(photo){
  const task=pendingVideoPreviewQueue.then(()=>photo._removed?null:extractPendingVideoPreviewNow(photo));
  pendingVideoPreviewQueue=task.catch(()=>{});
  return task
}

function extractPendingVideoPreviewNow(photo){
  if(!isVideoMedia(photo))return Promise.resolve();
  return new Promise(resolve=>{
    const video=document.createElement('video');
    video.preload='metadata';video.muted=true;video.playsInline=true;
    let done=false,timer;
    const finish=blob=>{
      if(done)return;done=true;clearTimeout(timer);
      video.onloadedmetadata=null;video.onloadeddata=null;video.onseeked=null;video.onerror=null;
      try{video.pause();video.removeAttribute('src');video.load()}catch(e){}
      if(blob&&!photo._removed){if(photo.posterUrl)URL.revokeObjectURL(photo.posterUrl);photo.posterBlob=blob;photo.posterUrl=URL.createObjectURL(blob)}
      if(!photo._removed)renderPendingPhotos();
      resolve()
    };
    photo._cancelPreview=()=>finish();
    const capture=()=>{
      if(done||video.seeking||video.readyState<2||!(video.videoWidth>0)||!(video.videoHeight>0))return;
      try{
        const canvas=document.createElement('canvas'),scale=Math.min(1,480/Math.max(video.videoWidth,video.videoHeight));
        canvas.width=Math.round(video.videoWidth*scale);canvas.height=Math.round(video.videoHeight*scale);
        const ctx=canvas.getContext('2d');if(!ctx){finish();return}
        ctx.drawImage(video,0,0,canvas.width,canvas.height);
        if(typeof ctx.getImageData==='function'){
          const pixels=ctx.getImageData(0,0,canvas.width,canvas.height).data;
          let nonBlack=false;
          for(let i=0;i<pixels.length;i+=4){if(pixels[i]>0||pixels[i+1]>0||pixels[i+2]>0){nonBlack=true;break}}
          if(!nonBlack){finish();return}
        }
        canvas.toBlob(blob=>finish(blob),'image/jpeg',0.75)
      }catch(e){finish()}
    };
    timer=setTimeout(()=>finish(),5000);
    video.onloadedmetadata=()=>{
      if(Number.isFinite(video.duration))photo.duration=video.duration;
      renderPendingPhotos();
      const seekTarget=Math.min(0.1,video.duration/2||0);
      if(seekTarget>0){
        video.onloadeddata=null;video.onseeked=capture;
        try{video.currentTime=seekTarget}catch(e){video.onseeked=null;video.onloadeddata=capture;capture()}
      }else{video.onseeked=null;video.onloadeddata=capture;capture()}
    };
    video.onerror=()=>finish();
    video.src=photo.url
  })
}

function releasePendingMedia(photo){
  photo._removed=true;
  photo.preUpload?.controller?.abort();
  photo._cancelPreview?.();
  URL.revokeObjectURL(photo.url);
  if(photo.posterUrl)URL.revokeObjectURL(photo.posterUrl)
}

function rememberSessionLocalPhotos(sessionId,item){
  if(!sessionId||!item||!Array.isArray(item.photos)||!item.photos.length)return;
  const blobs=item.photos.map(p=>p?._uploadedBlob||p?.file||null);
  if(!blobs.some(Boolean))return;
  const list=recentSessionPhotoBlobs.get(sessionId)||[];
  list.push({
    requestId:item.requestId||'',
    text:String(item.text||''),
    baselineCount:Number.isInteger(item.baselineCount)?item.baselineCount:0,
    blobs,
    transport:item.photos[0]?._uploadTransport||(typeof Tatai!=='undefined'?Tatai.net?.transport:null),
    at:Date.now(),
  });
  while(list.length>8)list.shift();
  recentSessionPhotoBlobs.set(sessionId,list);
  while(recentSessionPhotoBlobs.size>24){
    const oldest=recentSessionPhotoBlobs.keys().next().value;
    recentSessionPhotoBlobs.delete(oldest)
  }
}

function applyRecentSessionPhotoBlobs(sessionId,msgs){
  if(!sessionId||!recentSessionPhotoBlobs.has(sessionId)||!Array.isArray(msgs)||!msgs.length)return false;
  const list=recentSessionPhotoBlobs.get(sessionId);
  if(!Array.isArray(list)||!list.length){recentSessionPhotoBlobs.delete(sessionId);return false}
  const now=Date.now();
  let seededAny=false;
  for(let idx=list.length-1;idx>=0;idx--){
    const entry=list[idx];
    if(!entry||now-entry.at>5*60*1000){list.splice(idx,1);continue}
    const pseudo={
      requestId:entry.requestId,
      text:entry.text,
      baselineCount:entry.baselineCount,
      photos:entry.blobs.map(b=>({_uploadedBlob:b,_uploadTransport:entry.transport})),
    };
    if(seedMatchedServerMessageImages(pseudo,msgs)){
      seededAny=true;
      list.splice(idx,1)
    }
  }
  if(!list.length)recentSessionPhotoBlobs.delete(sessionId);
  return seededAny
}

function sessionUploadImagePath(sessionId,imageId){
  if(!sessionId||!imageId)return '';
  return ['','api','sessions',sessionId,'uploads',imageId].join('/')
}

function seedLocalUploadedImage(path,blob,transportOverride=null){
  if(!path||typeof path!=='string'||!path.startsWith('/api/')||!blob||isVideoMedia({url:path,type:blob.type}))return null;
  try{
    if(transportOverride?.images?.seed)return transportOverride.images.seed(path,blob);
    if(typeof Tatai!=='undefined'&&typeof Tatai.net?.seedImage==='function'){
      return Tatai.net.seedImage(path,blob)
    }
  }catch(e){}
  return null
}

function rememberDraftPhotoBlobs(threadId,text,blobs,transportOverride=null){
  if(!threadId||!Array.isArray(blobs)||!blobs.length)return;
  recentDraftPhotoBlobs.delete(threadId);
  recentDraftPhotoBlobs.set(threadId,{
    text:String(text||''),
    blobs:blobs.slice(),
    transport:transportOverride||(typeof Tatai!=='undefined'?Tatai.net?.transport:null),
    at:Date.now(),
  });
  while(recentDraftPhotoBlobs.size>12){
    const oldest=recentDraftPhotoBlobs.keys().next().value;
    recentDraftPhotoBlobs.delete(oldest)
  }
}

function applyDraftPhotoBlobsForSession(sessionId,msgs){
  if(!sessionId||!recentDraftPhotoBlobs.has(sessionId)||!Array.isArray(msgs)||!msgs.length)return false;
  const entry=recentDraftPhotoBlobs.get(sessionId);
  if(!entry||Date.now()-entry.at>5*60*1000){
    recentDraftPhotoBlobs.delete(sessionId);
    return false
  }
  const matched=msgs.find(m=>m?.role==='user'&&Array.isArray(m.images)&&m.images.length===entry.blobs.length&&(!entry.text||m.text===entry.text||String(m.text||'').includes(entry.text)));
  if(!matched)return false;
  for(let i=0;i<entry.blobs.length;i++){
    seedLocalUploadedMedia(matched.images[i]?.url,entry.blobs[i],entry.transport)
  }
  recentDraftPhotoBlobs.delete(sessionId);
  return true
}

function seedMatchedServerMessageImages(item,msgs){
  if(!item||!Array.isArray(item.photos)||!item.photos.length||!Array.isArray(msgs)||!msgs.length)return false;
  let matched=null;
  if(item.requestId){
    matched=msgs.find(m=>m?.role==='user'&&m.request_id&&m.request_id===item.requestId&&Array.isArray(m.images)&&m.images.length===item.photos.length)||null
  }
  if(!matched){
    const minIdx=Number.isInteger(item.baselineCount)?Math.max(0,item.baselineCount):0;
    for(let i=msgs.length-1;i>=minIdx;i--){
      const m=msgs[i];
      if(!m||m.role!=='user'||!Array.isArray(m.images)||m.images.length!==item.photos.length)continue;
      if(!item.text||m.text===item.text||String(m.text||'').includes(item.text)){
        matched=m;
        break
      }
    }
  }
  if(!matched)return false;
  let seeded=false;
  for(let i=0;i<item.photos.length;i++){
    const photo=item.photos[i];
    const blob=photo?._uploadedBlob||photo?.file||null;
    const url=matched.images[i]?.url;
    if(url&&blob&&seedLocalUploadedMedia(url,blob,photo?._uploadTransport||null))seeded=true
  }
  return seeded
}

function currentPhotoDraftKey(){
  if(typeof selected!=='undefined'&&selected)return selected;
  if(typeof draft!=='undefined'&&draft)return 'new:'+(draft.root||'');
  return null
}

function currentUploadTarget(){
  const compId=(typeof Tatai!=='undefined'&&typeof Tatai.computers?.activeId==='function')?(Tatai.computers.activeId()||''):'';
  if(typeof selected!=='undefined'&&selected){
    return {kind:'session',id:selected,targetKey:'session:'+selected,compId}
  }
  if(typeof draft!=='undefined'&&draft&&draft.id){
    return {kind:'draft',id:draft.id,targetKey:'draft:'+draft.id,compId}
  }
  return null
}

function acquirePreUploadSlot(){
  if(preUploadActive<PREUPLOAD_CONCURRENCY){
    preUploadActive++;
    return Promise.resolve()
  }
  return new Promise(resolve=>preUploadWaiters.push(resolve))
}

function releasePreUploadSlot(){
  const next=preUploadWaiters.shift();
  if(next)next();
  else preUploadActive=Math.max(0,preUploadActive-1)
}

async function compressImageForUpload(file,type){
  const fallback={file,type};
  if(!file||!['image/png','image/jpeg','image/webp'].includes(type))return fallback;
  if(typeof file.size!=='number'||file.size<=PHOTO_COMPRESS_MIN_BYTES)return fallback;
  if(typeof createImageBitmap!=='function')return fallback;
  if(typeof OffscreenCanvas==='undefined'&&(typeof document==='undefined'||typeof document.createElement!=='function'))return fallback;
  let bitmap=null;
  try{
    bitmap=await createImageBitmap(file);
    const srcW=bitmap.width||0,srcH=bitmap.height||0;
    if(!srcW||!srcH)return fallback;
    const scale=Math.min(1,PHOTO_COMPRESS_MAX_DIM/Math.max(srcW,srcH));
    const dstW=Math.max(1,Math.round(srcW*scale));
    const dstH=Math.max(1,Math.round(srcH*scale));
    let canvas,ctx,toBlob;
    if(typeof OffscreenCanvas!=='undefined'){
      canvas=new OffscreenCanvas(dstW,dstH);
      ctx=canvas.getContext('2d');
      toBlob=(mime,quality)=>canvas.convertToBlob({type:mime,quality});
    }else{
      canvas=document.createElement('canvas');
      canvas.width=dstW;
      canvas.height=dstH;
      ctx=canvas.getContext('2d');
      toBlob=(mime,quality)=>new Promise(resolve=>canvas.toBlob(resolve,mime,quality));
    }
    if(!ctx)return fallback;
    ctx.drawImage(bitmap,0,0,dstW,dstH);
    let blob=null,outType='image/webp';
    try{
      blob=await toBlob('image/webp',0.85);
      if(!blob||blob.type!=='image/webp')blob=null
    }catch(e){blob=null}
    if(!blob){
      outType='image/jpeg';
      if(type==='image/png'){
        ctx.globalCompositeOperation='destination-over';
        ctx.fillStyle='#FFFFFF';
        ctx.fillRect(0,0,dstW,dstH);
        ctx.globalCompositeOperation='source-over';
      }
      try{blob=await toBlob('image/jpeg',0.86)}catch(e){blob=null}
    }
    if(!blob||!blob.size||blob.size>=file.size*0.82)return fallback;
    const ext=outType==='image/webp'?'webp':'jpg';
    const baseName=String(file.name||'image').replace(/\.[^.]+$/,'');
    let outFile=blob;
    if(typeof File==='function'){
      try{outFile=new File([blob],baseName+'.'+ext,{type:outType})}catch(e){}
    }
    return {file:outFile,type:outType}
  }catch(e){
    return fallback
  }finally{
    try{bitmap?.close?.()}catch(e){}
  }
}

function startPhotoPreUpload(photo){
  if(!photo||photo._removed)return null;
  if(typeof Tatai==='undefined'||typeof Tatai.net?.upload!=='function')return null;
  const target=currentUploadTarget();
  if(!target)return null;
  const cur=photo.preUpload;
  if(cur&&cur.targetKey===target.targetKey&&cur.compId===target.compId&&(cur.imageId||cur.inFlight))return cur.promise||null;
  cur?.controller?.abort();
  const state={targetKey:target.targetKey,compId:target.compId,inFlight:true,imageId:null,url:'',promise:null,controller:new AbortController()};
  photo.preUpload=state;
  pendingPhotoTiles.get(photo)?.classList?.add?.('is-uploading');
  const task=(async()=>{
    await acquirePreUploadSlot();
    try{
      if(photo._removed)return null;
      const prepared=isVideoMedia(photo)?{file:photo.file,type:photo.type}:await compressImageForUpload(photo.file,photo.type);
      if(photo._removed)return null;
      const curComp=(typeof Tatai!=='undefined'&&typeof Tatai.computers?.activeId==='function')?(Tatai.computers.activeId()||''):'';
      if(curComp!==target.compId)return null;
      const uploadTransport=typeof Tatai!=='undefined'?Tatai.net?.transport:null;
      const uploadType=prepared.type||photo.type;
      const upload=()=>{
        if(photo._removed||state.controller.signal.aborted)return null;
        const path=target.kind==='draft'?'/api/drafts/'+target.id+'/uploads':'/api/sessions/'+target.id+'/uploads';
        return Tatai.net.upload(path,prepared.file,uploadType,{signal:state.controller.signal,onProgress:progress=>updatePhotoUploadProgress(photo,progress)})
      };
      const res=isVideoMedia(photo)?await withVideoUploadSlot(upload):await upload();
      if(!res)return null;
      const data=await readJson(res).catch(error=>{if(!res.ok)return {};throw error});
      if(!res.ok||!data?.image_id){state.error=uploadProblem(res.status,data);state.status=res.status;
        if(currentPhotoDraftKey()===(target.kind==='session'?target.id:'new:'+(draft?.root||'')))$('photo-error').textContent=state.error;
        return null;}
      if(photo._removed||photo.preUpload!==state)return null;
      state.meta=data;
      state.imageId=data.image_id;
      if(target.kind==='session'&&data.poster_url)photo.serverPosterUrl=data.poster_url;
      photo.uploadPercent=100;
      if(!photo.duration&&data.duration)photo.duration=data.duration;
      state.url=typeof data.url==='string'?data.url:'';
      photo._uploadedBlob=prepared.file;
      photo._uploadedType=uploadType;
      photo._uploadTransport=uploadTransport;
      const uploadUrl=state.url&&state.url.startsWith('/api/')?state.url:
        (target.kind==='session'?sessionUploadImagePath(target.id,data.image_id):'/api/drafts/'+target.id+'/uploads/'+data.image_id);
      seedLocalUploadedMedia(uploadUrl,prepared.file,uploadTransport);
      return data.image_id
    }catch(e){
      return null
    }finally{
      releasePreUploadSlot();
      state.inFlight=false;
      if(photo.preUpload===state){pendingPhotoTiles.get(photo)?.classList?.remove?.('is-uploading');
        if(!photo._removed)renderPendingPhotos()}
    }
  })();
  state.promise=task;
  return task
}

function renderPendingPhotos(){
  const container=$('pending-photos');
  container.hidden=!pendingPhotos.length;
  container.replaceChildren(...pendingPhotos.map((photo,index)=>{
    const tile=document.createElement('div');
    tile.className='pending-photo'+(isVideoMedia(photo)?' is-video':'')+(photo.preUpload?.inFlight?' is-uploading':'');
    pendingPhotoTiles.set(photo,tile);
    const image=document.createElement('img');
    const poster=photo.serverPosterUrl||photo.posterUrl;
    if(!isVideoMedia(photo))image.src=photo.url;
    else if(poster){
      if(photo.serverPosterUrl&&typeof attachManagedImage==='function')attachManagedImage(image,tile,poster);
      else image.src=poster
    }else image.hidden=true;
    image.alt=photo.file.name;
    const remove=document.createElement('button');
    remove.type='button';
    remove.textContent='×';
    remove.setAttribute('aria-label','移除附件 '+(index+1));
    remove.addEventListener('click',event=>{
      event.stopPropagation();
      releasePendingMedia(photo);
      const idx=pendingPhotos.indexOf(photo);
      if(idx>=0)pendingPhotos.splice(idx,1);
      if(typeof photoDrafts!=='undefined'&&photoDrafts)photoDrafts.persist(currentPhotoDraftKey(),pendingPhotos);
      renderPendingPhotos()
    });
    tile.append(image,remove);
    if(isVideoMedia(photo)){
      const play=document.createElement('span');play.className='pending-video-play';play.textContent='▶';
      const duration=document.createElement('span');duration.className='pending-video-duration';
      duration.textContent=photo.duration?mediaDurationLabel(photo.duration):'视频';tile.append(play,duration);
      tile.tabIndex=0;tile.setAttribute('role','button');tile.setAttribute('aria-label','预览视频 '+photo.file.name);
      const preview=()=>{const gallery=pendingPhotos.map(p=>({src:p.url,alt:p.file.name,...(isVideoMedia(p)?{kind:'video'}:{})}));openLightbox(photo.url,photo.file.name,gallery,pendingPhotos.indexOf(photo))};
      tile.addEventListener('click',preview);
      tile.addEventListener('keydown',event=>{if(event.target===tile&&(event.key==='Enter'||event.key===' ')){event.preventDefault();preview()}})
    }
    if(photo.preUpload?.inFlight){
      const bar=document.createElement('progress');bar.className='pending-photo-progress';bar.max=100;
      if(photo.uploadPercent!==null)bar.value=photo.uploadPercent||0;
      const label=document.createElement('span');label.className='pending-photo-progress-label';
      label.textContent=photo.uploadPercent===null?'正在上传…':(photo.uploadPercent||0)+'%';tile.append(bar,label)
    }
    return tile
  }));
  if(typeof selected!=='undefined'&&selected&&typeof tasks!=='undefined'&&Array.isArray(tasks)&&typeof renderComposer==='function'){
    const t=tasks.find(x=>x.session_id===selected);
    if(t)renderComposer(t)
  }else if(typeof draft!=='undefined'&&draft&&typeof renderDraftComposer==='function'){
    renderDraftComposer()
  }
}

function clearPendingPhotos(){
  for(const photo of pendingPhotos){
    releasePendingMedia(photo)
  }
  pendingPhotos=[];
  if(typeof photoDrafts!=='undefined'&&photoDrafts)photoDrafts.clear(currentPhotoDraftKey(),{revoke:false});
  $('photo-input').value='';
  renderPendingPhotos();
  $('photo-error').textContent=''
}

function switchPendingPhotos(fromKey,toKey){
  if(fromKey&&fromKey!==toKey&&typeof photoDrafts!=='undefined'&&photoDrafts){
    photoDrafts.stash(fromKey,pendingPhotos)
  }
  $('photo-input').value='';
  $('photo-error').textContent='';
  if(!toKey||typeof photoDrafts==='undefined'||!photoDrafts){
    pendingPhotos=[];
    renderPendingPhotos();
    return
  }
  pendingPhotos=photoDrafts.restore(toKey,loaded=>{
    if(currentPhotoDraftKey()===toKey&&!pendingPhotos.length&&loaded.length){
      pendingPhotos=loaded;
      for(const p of pendingPhotos)startPhotoPreUpload(p);
      renderPendingPhotos()
    }
  });
  for(const p of pendingPhotos)startPhotoPreUpload(p);
  renderPendingPhotos()
}

function addPhotos(files){
  $('photo-error').textContent='';
  let added=false;
  const fresh=[];
  for(const file of files){
    if(pendingPhotos.length>=MAX_PENDING_PHOTOS){
      const hasVideo=pendingPhotos.some(isVideoMedia)||isVideoMedia({file});
      $('photo-error').textContent=typeof uiText==='function'?uiText(hasVideo?'composer.maxAttachments':'composer.maxPhotos',hasVideo?'每次最多选择 8 个附件':'每次最多选择 8 张图片'):(hasVideo?'每次最多选择 8 个附件':'每次最多选择 8 张图片');
      break
    }
    const type=normalizedMediaType(file);
    const video=['video/mp4','video/quicktime','video/webm','video/x-m4v','video/m4v'].includes(type);
    if(!video&&!['image/jpeg','image/png','image/webp','image/gif','image/heic','image/heif'].includes(type)){
      $('photo-error').textContent='请选择 JPEG、PNG、WebP、GIF、HEIC 图片或 MP4、MOV、WebM、M4V 视频';
      continue
    }
    if(file.size>(video?64:8)*1024*1024){$('photo-error').textContent=video?'单个视频不能超过 64 MB':'单张图片不能超过 8 MB';continue}
    if(!file.size){$('photo-error').textContent='不能上传空文件';continue}
    const photo={file,type,url:URL.createObjectURL(file),...(video?{kind:'video'}:{})};
    pendingPhotos.push(photo);
    fresh.push(photo);
    added=true
  }
  for(const p of fresh){startPhotoPreUpload(p);if(isVideoMedia(p))extractPendingVideoPreview(p)}
  renderPendingPhotos();
  if(added&&typeof photoDrafts!=='undefined'&&photoDrafts)photoDrafts.persist(currentPhotoDraftKey(),pendingPhotos)
}
