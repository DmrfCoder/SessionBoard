// Reading board replies: bounded JSON reads and readable errors.

// Keep the deadline active until the JSON has arrived. Public reads traverse the reverse tunnel.
async function fetchBoardJson(path,options={},timeout=(boardBase||(typeof Tatai!=='undefined'&&(Tatai.net?.isRelay||Tatai.computers?.isActiveRemote?.())))?20000:8000){
  const controller=new AbortController(),outer=options.signal;
  const abort=()=>controller.abort();
  const timer=setTimeout(abort,timeout);
  try{
    if(outer?.aborted)abort();
    else outer?.addEventListener('abort',abort,{once:true});
    const response=await fetch(path,{cache:'no-store',...options,signal:controller.signal});
    if(!response.ok)throw Error('HTTP '+response.status);
    return await readJson(response);
  }finally{
    clearTimeout(timer);
    outer?.removeEventListener('abort',abort);
  }
}

// Parse a board reply. A refusal from the remote gateway or a dropped tunnel comes back as plain text,
// which Safari would report only as "The string did not match the expected pattern".
async function readJson(response){
  const text=await response.text();
  try{return JSON.parse(text)}catch(e){throw Error(responseProblem(response.status))}
}

function responseProblem(status){
  if(status===403)return '外网网关拒绝了这个请求（403），服务器上的网关可能需要更新';
  if(status===413)return '内容太大，外网网关没有接收（413）';
  if(status===502||status===503||status===504)return '暂时连不上这台 Mac 上的看板，请稍后重试';
  return status>=200&&status<300?'看板返回了无法识别的内容，请刷新后重试':'请求失败（HTTP '+status+'），请稍后重试'
}

async function requestWorktreeJson(path,body,signal){
  const options={cache:'no-store',signal};
  if(body!==undefined)Object.assign(options,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const response=await fetch(path,options);
  const data=await readJson(response);
  if(!response.ok||data.ok===false){
    const message=typeof data.error==='string'?data.error:data.message;
    throw Object.assign(Error(message||responseProblem(response.status)),{status:response.status,data})
  }
  return data
}

async function uploadPhotosConcurrently(photos,existingIds,uploadFn,concurrency=4,targetCtx=null){
  const start=existingIds.length,total=(photos?.length||0)-start;
  if(total<=0)return existingIds;
  const results=new Array(total);
  let next=0,firstError=null;
  const workerCount=Math.min(Math.max(1,concurrency),total);
  const matchesTarget=pre=>Boolean(
    pre&&targetCtx&&pre.targetKey&&pre.targetKey===targetCtx.targetKey&&(pre.compId||'')===(targetCtx.compId||'')
  );
  async function worker(){
    while(!firstError){
      const slot=next++;
      if(slot>=total)return;
      const photo=photos[start+slot];
      try{
        const uploadTransport=typeof Tatai!=='undefined'?Tatai.net?.transport:null;
        const seedSessionUrl=(imageId,returnedUrl,blob)=>{
          if(typeof seedLocalUploadedImage!=='function'||!blob||!imageId)return;
          const path=(typeof returnedUrl==='string'&&returnedUrl.startsWith('/api/'))
            ?returnedUrl
            :(targetCtx?.sessionId&&typeof sessionUploadImagePath==='function'?sessionUploadImagePath(targetCtx.sessionId,imageId):'');
          if(path)seedLocalUploadedImage(path,blob,photo?._uploadTransport||uploadTransport)
        };
        const pre=photo?.preUpload;
        if(matchesTarget(pre)){
          if(pre.imageId){
            seedSessionUrl(pre.imageId,pre.url,photo._uploadedBlob||photo.file);
            results[slot]=pre.imageId;
            continue
          }
          if(pre.promise){
            const preId=await pre.promise.catch(()=>null);
            if(preId){
              seedSessionUrl(preId,pre.url,photo._uploadedBlob||photo.file);
              results[slot]=preId;
              continue
            }
          }
        }
        let uploadPhoto=photo;
        if(typeof compressImageForUpload==='function'&&photo?.file){
          const prepared=await compressImageForUpload(photo.file,photo.type);
          if(prepared&&prepared.file&&prepared.file!==photo.file){
            uploadPhoto={...photo,file:prepared.file,type:prepared.type||photo.type}
          }
        }
        const uploaded=await uploadFn(uploadPhoto);
        const result=await readJson(uploaded);
        if(!uploaded.ok)throw Error(result.error||'图片上传失败');
        if(photo){
          photo._uploadedBlob=uploadPhoto.file;
          photo._uploadedType=uploadPhoto.type;
          photo._uploadTransport=uploadTransport
        }
        seedSessionUrl(result.image_id,result.url,uploadPhoto.file);
        results[slot]=result.image_id
      }catch(err){
        if(!firstError)firstError=err;
        return
      }
    }
  }
  await Promise.all(Array.from({length:workerCount},worker));
  for(let i=0;i<total&&results[i];i++)existingIds.push(results[i]);
  if(firstError)throw firstError;
  return existingIds
}
