// Unsent follow-up text, kept per session.

// Each session keeps its own unsent follow-up text; switching sessions never carries it over.
function createDraftStore(storage,prefix){
  const memory=new Map();
  const scopedKey=id=>(typeof activeComputerScope==='function'?activeComputerScope():'')+id;
  return{
    load(id){
      const key=scopedKey(id);
      if(memory.has(key))return memory.get(key);
      try{return storage?.getItem(prefix+key)||''}catch(e){return ''}
    },
    save(id,text){
      if(!id)return;
      const key=scopedKey(id);
      if(text)memory.set(key,text);else memory.delete(key);
      try{
        if(text)storage?.setItem(prefix+key,text);else storage?.removeItem(prefix+key)
      }catch(e){}
    }}
}

// Persistent IndexedDB store for unsent composer photo drafts (raw Uint8Array bytes, never raw Blobs).
function idbPhotoDraftStore(idb=(typeof indexedDB!=='undefined'?indexedDB:null),dbName='session-board-photo-drafts'){
  if(!idb||typeof idb.open!=='function')return null;
  let opening=null;
  const STORE='photo_drafts';
  const db=()=>opening||(opening=new Promise((resolve,reject)=>{
    try{
      const request=idb.open(dbName,1);
      request.onupgradeneeded=()=>{
        const res=request.result;
        if(!res.objectStoreNames.contains(STORE))res.createObjectStore(STORE)
      };
      request.onsuccess=()=>{
        const handle=request.result;
        handle.onversionchange=()=>{try{handle.close()}catch{}opening=null};
        resolve(handle)
      };
      request.onerror=()=>{opening=null;reject(request.error||Error('IndexedDB open failed'))}
    }catch(e){opening=null;reject(e)}
  }));
  const run=(mode,work)=>db().then(handle=>new Promise((resolve,reject)=>{
    let settled=false,result;
    const done=value=>{result=value};
    const finish=()=>{if(!settled){settled=true;resolve(result)}};
    const fail=err=>{if(!settled){settled=true;reject(err)}};
    try{
      const tx=handle.transaction(STORE,mode),store=tx.objectStore(STORE);
      tx.oncomplete=finish;
      tx.onerror=()=>fail(tx.error);
      tx.onabort=()=>fail(tx.error||Error('IndexedDB transaction aborted'));
      work(store,done,fail)
    }catch(e){fail(e)}
  }));
  return{
    async get(key){
      if(!key)return [];
      try{
        const entry=await run('readonly',(store,done,fail)=>{
          const r=store.get(key);
          r.onsuccess=()=>done(r.result||null);
          r.onerror=()=>fail(r.error)
        });
        return Array.isArray(entry?.items)?entry.items:[]
      }catch(e){return []}
    },
    async put(key,records,maxSessions=16){
      if(!key)return;
      try{
        const entry={items:records,savedAt:Date.now()};
        await run('readwrite',(store,_done,fail)=>{
          const putReq=store.put(entry,key);
          putReq.onerror=()=>fail(putReq.error);
          if(typeof store.openCursor==='function'){
            putReq.onsuccess=()=>{
              try{
                const all=store.openCursor(),seen=[];
                all.onerror=()=>{};
                all.onsuccess=()=>{
                  const cursor=all.result;
                  if(cursor){
                    seen.push([cursor.key,Number(cursor.value?.savedAt||0)]);
                    cursor.continue();
                    return
                  }
                  if(seen.length<=maxSessions)return;
                  seen.sort((a,b)=>{
                    if(b[1]!==a[1])return b[1]-a[1];
                    if(a[0]===key)return -1;
                    if(b[0]===key)return 1;
                    return 0
                  });
                  for(const [k] of seen.slice(maxSessions))if(k!==key)store.delete(k)
                }
              }catch(e){}
            }
          }
        })
      }catch(e){}
    },
    async remove(key){
      if(!key)return;
      try{
        await run('readwrite',(store,_done,fail)=>{
          const r=store.delete(key);
          r.onerror=()=>fail(r.error)
        })
      }catch(e){}
    }
  }
}

function createPhotoDraftStore(idbStore=null,{URL:urlApi=(typeof URL!=='undefined'?URL:null),maxSessions=20}={}){
  const memory=new Map(),versions=new Map();
  const bump=key=>{
    const next=(versions.get(key)||0)+1;
    versions.set(key,next);
    return next
  };
  const revokeList=list=>{
    if(!urlApi||typeof urlApi.revokeObjectURL!=='function')return;
    for(const item of list||[])for(const url of [item?.url,item?.posterUrl])if(url)try{urlApi.revokeObjectURL(url)}catch(e){}
  };
  const stash=(key,list)=>{
    if(!key)return;
    memory.delete(key);
    if(Array.isArray(list)&&list.length){
      memory.set(key,[...list]);
      while(memory.size>maxSessions){
        const oldestKey=memory.keys().next().value;
        const evicted=memory.get(oldestKey)||[];
        memory.delete(oldestKey);
        revokeList(evicted)
      }
    }
  };
  const readBytes=async file=>{
    if(!file)return null;
    if(typeof file.arrayBuffer==='function')return new Uint8Array(await file.arrayBuffer());
    if(file.bytes instanceof Uint8Array)return new Uint8Array(file.bytes);
    if(typeof Response==='function'&&typeof Blob==='function'&&file instanceof Blob)return new Uint8Array(await new Response(file).arrayBuffer());
    return null
  };
  const makePhotoFromRecord=rec=>{
    const raw=rec?.bytes;
    const isBuf=raw instanceof ArrayBuffer||Object.prototype.toString.call(raw)==='[object ArrayBuffer]';
    const len=isBuf?raw.byteLength:(ArrayBuffer.isView(raw)?raw.byteLength:0);
    if(!len||len>8*1024*1024||!String(rec?.type||'image/png').startsWith('image/')||/\.(mp4|mov|webm|m4v)$/i.test(rec?.name||''))return null;
    const type=String(rec?.type||'image/png');
    const name=String(rec?.name||'photo.png');
    let file=null;
    if(typeof File==='function'){
      try{file=new File([raw],name,{type})}catch(e){}
    }
    if(!file&&typeof Blob==='function'){
      file=new Blob([raw],{type});
      try{file.name=name}catch(e){}
    }
    if(!file)return null;
    const url=urlApi&&typeof urlApi.createObjectURL==='function'?urlApi.createObjectURL(file):'';
    return{file,type,url}
  };
  return{
    stash,
    async persist(key,list){
      if(!key)return;
      const ver=bump(key);
      stash(key,list);
      if(!idbStore)return;
      if(!Array.isArray(list)||!list.length){
        try{await idbStore.remove?.(key)}catch(e){}
        return
      }
      const snapshot=[...list],records=[];
      try{
        for(const item of snapshot){
          if(item?.kind==='video'||String(item?.type||item?.file?.type||'').startsWith('video/')||/\.(mp4|mov|webm|m4v)$/i.test(item?.file?.name||'')||item?.file?.size>8*1024*1024)continue;
          const bytes=await readBytes(item?.file);
          if(!bytes||!bytes.byteLength)continue;
          records.push({bytes,name:String(item?.file?.name||'photo.png'),type:String(item?.type||item?.file?.type||'image/png')})
        }
        if(versions.get(key)!==ver)return;
        if(records.length)await idbStore.put?.(key,records);
        else await idbStore.remove?.(key)
      }catch(e){}
    },
    clear(key,{revoke=true}={}){
      if(!key)return;
      bump(key);
      const prev=memory.get(key)||[];
      memory.delete(key);
      if(revoke)revokeList(prev);
      if(idbStore&&typeof idbStore.remove==='function'){
        try{Promise.resolve(idbStore.remove(key)).catch(()=>{})}catch(e){}
      }
    },
    restore(key,onAsyncLoaded){
      if(!key)return [];
      if(memory.has(key)){
        const existing=memory.get(key);
        memory.delete(key);
        memory.set(key,existing);
        return [...existing]
      }
      if(idbStore&&typeof idbStore.get==='function'){
        const startVer=versions.get(key)||0;
        Promise.resolve(idbStore.get(key)).then(records=>{
          if((versions.get(key)||0)!==startVer||memory.has(key))return;
          if(!Array.isArray(records)||!records.length)return;
          const restored=[];
          for(const rec of records){
            const item=makePhotoFromRecord(rec);
            if(item)restored.push(item)
          }
          if(!restored.length)return;
          stash(key,restored);
          onAsyncLoaded?.([...restored])
        }).catch(()=>{})
      }
      return []
    }
  }
}
