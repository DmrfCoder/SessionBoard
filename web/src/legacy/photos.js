// Photos waiting to be sent with the next message, with smart compression & background pre-upload.
const MAX_PENDING_PHOTOS=8;
const PHOTO_COMPRESS_MIN_BYTES=350*1024;
const PHOTO_COMPRESS_MAX_DIM=2048;
const PREUPLOAD_CONCURRENCY=4;
let preUploadActive=0;
const preUploadWaiters=[];
const pendingPhotoTiles=new WeakMap();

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
  const state={targetKey:target.targetKey,compId:target.compId,inFlight:true,imageId:null,promise:null};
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
      const uploadType=prepared.type||photo.type;
      const res=target.kind==='draft'
        ?await Tatai.net.upload('/api/drafts/'+target.id+'/uploads',prepared.file,uploadType)
        :await Tatai.net.upload('/api/sessions/'+target.id+'/uploads',prepared.file,uploadType);
      const data=await readJson(res);
      if(!res.ok||!data?.image_id)return null;
      state.imageId=data.image_id;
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
