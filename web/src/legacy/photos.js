// Photos waiting to be sent with the next message.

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
      pendingPhotos.splice(index,1);
      renderPendingPhotos()
    });
    tile.append(image,remove);
    return tile
  }))
}

function clearPendingPhotos(){
  for(const photo of pendingPhotos)URL.revokeObjectURL(photo.url);
  pendingPhotos=[];
  $('photo-input').value='';
  renderPendingPhotos();
  $('photo-error').textContent=''
}

function addPhotos(files){
  $('photo-error').textContent='';
  for(const file of files){
    if(pendingPhotos.length>=4){$('photo-error').textContent='每次最多选择 4 张图片';break}
    const type=file.type||(/\.heic$/i.test(file.name)?'image/heic':/\.heif$/i.test(file.name)?'image/heif':'');
    if(!['image/jpeg','image/png','image/webp','image/gif','image/heic','image/heif'].includes(type)){
      $('photo-error').textContent='请选 JPEG、PNG、WebP、GIF 或 HEIC 图片';
      continue
    }
    if(file.size>8*1024*1024){$('photo-error').textContent='单张图片不能超过 8 MB';continue}
    pendingPhotos.push({file,type,url:URL.createObjectURL(file)})
  }
  renderPendingPhotos()
}
