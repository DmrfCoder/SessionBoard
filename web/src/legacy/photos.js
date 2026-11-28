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
  if(!path||typeof path!=='string'||!path.startsWith('/api/')||!blob)return null;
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
    seedLocalUploadedImage(matched.images[i]?.url,entry.blobs[i],entry.transport)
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
    if(url&&blob&&seedLocalUploadedImage(url,blob,photo?._uploadTransport||null))seeded=true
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
  const state={targetKey:target.targetKey,compId:target.compId,inFlight:true,imageId:null,url:'',promise:null};
  photo.preUpload=state;
  pendingPhotoTiles.get(photo)?.classList?.add?.('is-uploading');
  const task=(async()=>{
    await acquirePreUploadSlot();
    try{
      if(photo._removed)return null;
      const prepared=await compressImageForUpload(photo.file,photo.type);
      if(photo._removed)return null;
      const curComp=(typeof Tatai!=='undefined'&&typeof Tatai.computers?.activeId==='function')?(Tatai.computers.activeId()||''):'';
      if(curComp!==target.compId)return null;
      const uploadTransport=typeof Tatai!=='undefined'?Tatai.net?.transport:null;
      const uploadType=prepared.type||photo.type;
      const res=target.kind==='draft'
        ?await Tatai.net.upload('/api/drafts/'+target.id+'/uploads',prepared.file,uploadType)
        :await Tatai.net.upload('/api/sessions/'+target.id+'/uploads',prepared.file,uploadType);
      const data=await readJson(res);
      if(!res.ok||!data?.image_id)return null;
      state.imageId=data.image_id;
      state.url=typeof data.url==='string'?data.url:'';
      photo._uploadedBlob=prepared.file;
      photo._uploadedType=uploadType;
      photo._uploadTransport=uploadTransport;
      if(target.kind==='session'){
        const sessionUploadUrl=state.url&&state.url.startsWith('/api/')?state.url:sessionUploadImagePath(target.id,data.image_id);
        seedLocalUploadedImage(sessionUploadUrl,prepared.file,uploadTransport)
      }
      return data.image_id
    }catch(e){
      return null
    }finally{
      releasePreUploadSlot();
      state.inFlight=false;
      pendingPhotoTiles.get(photo)?.classList?.remove?.('is-uploading')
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
    tile.className='pending-photo'+(photo.preUpload?.inFlight?' is-uploading':'');
    pendingPhotoTiles.set(photo,tile);
    const image=document.createElement('img');
    image.src=photo.url;
    image.alt=photo.file.name;
    const remove=document.createElement('button');
    remove.type='button';
    remove.textContent='×';
    remove.setAttribute('aria-label','移除图片 '+(index+1));
    remove.addEventListener('click',()=>{
      photo._removed=true;
      URL.revokeObjectURL(photo.url);
      const idx=pendingPhotos.indexOf(photo);
      if(idx>=0)pendingPhotos.splice(idx,1);
      if(typeof photoDrafts!=='undefined'&&photoDrafts)photoDrafts.persist(currentPhotoDraftKey(),pendingPhotos);
      renderPendingPhotos()
    });
    tile.append(image,remove);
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
    photo._removed=true;
    URL.revokeObjectURL(photo.url)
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
      $('photo-error').textContent=typeof uiText==='function'?uiText('composer.maxPhotos','每次最多选择 8 张图片'):'每次最多选择 8 张图片';
      break
    }
    const type=file.type||(/\.heic$/i.test(file.name)?'image/heic':/\.heif$/i.test(file.name)?'image/heif':'');
    if(!['image/jpeg','image/png','image/webp','image/gif','image/heic','image/heif'].includes(type)){
      $('photo-error').textContent='请选 JPEG、PNG、WebP、GIF 或 HEIC 图片';
      continue
    }
    if(file.size>8*1024*1024){$('photo-error').textContent='单张图片不能超过 8 MB';continue}
    const photo={file,type,url:URL.createObjectURL(file)};
    pendingPhotos.push(photo);
    fresh.push(photo);
    added=true
  }
  for(const p of fresh)startPhotoPreUpload(p);
  renderPendingPhotos();
  if(added&&typeof photoDrafts!=='undefined'&&photoDrafts)photoDrafts.persist(currentPhotoDraftKey(),pendingPhotos)
}
