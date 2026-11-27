// Photos waiting to be sent with the next message.
const MAX_PENDING_PHOTOS=8;

function currentPhotoDraftKey(){
  if(typeof selected!=='undefined'&&selected)return selected;
  if(typeof draft!=='undefined'&&draft)return 'new:'+(draft.root||'');
  return null
}

function renderPendingPhotos(){
  const container=$('pending-photos');
  container.hidden=!pendingPhotos.length;
  container.replaceChildren(...pendingPhotos.map((photo,index)=>{
    const tile=document.createElement('div');
    tile.className='pending-photo';
    const image=document.createElement('img');
    image.src=photo.url;
    image.alt=photo.file.name;
    const remove=document.createElement('button');
    remove.type='button';
    remove.textContent='×';
    remove.setAttribute('aria-label','移除图片 '+(index+1));
    remove.addEventListener('click',()=>{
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
  for(const photo of pendingPhotos)URL.revokeObjectURL(photo.url);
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
      renderPendingPhotos()
    }
  });
  renderPendingPhotos()
}

function addPhotos(files){
  $('photo-error').textContent='';
  let added=false;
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
    pendingPhotos.push({file,type,url:URL.createObjectURL(file)});
    added=true
  }
  renderPendingPhotos();
  if(added&&typeof photoDrafts!=='undefined'&&photoDrafts)photoDrafts.persist(currentPhotoDraftKey(),pendingPhotos)
}
