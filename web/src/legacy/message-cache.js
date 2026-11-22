// Conversation cache: in memory and in IndexedDB, merged with partial /messages replies.

// Conversations already opened render at once; later reads fetch only what changed.
function createMessageCache(store,limit){
  const memory=new Map();
  function remember(id,entry){
    memory.delete(id);
    memory.set(id,entry);
    while(memory.size>limit)memory.delete(memory.keys().next().value)
  }
  return{
    peek(id){return memory.get(id)||null},
    async load(id){
      if(memory.has(id))return memory.get(id);
      try{
        const entry=await store?.get(id);
        if(entry&&Array.isArray(entry.messages)&&!memory.has(id))remember(id,entry);
        return memory.get(id)||null
      }catch(e){return null}
    },
    save(id,messages,revision,stamp=null){
      const entry={messages,revision,stamp,savedAt:Date.now()};
      remember(id,entry);
      try{store?.put(id,entry,limit)?.catch?.(()=>{})}catch(e){}
    }}
}

// Splice a /messages reply into what the browser holds; null when the reply starts past it or prefix drifted.
function prefixSig(list){
  let total=0;
  const tags=[];
  for(const m of list){
    const text=typeof m?.text==='string'?m.text:'';
    total+=text.length;
    tags.push(String(m?.role||'').slice(0,1)+String(m?.reply_source||'').slice(0,1)+String(m?.phase||'').slice(0,1))
  }
  return list.length+':'+total+':'+tags.join(',')
}

function mergeMessages(old,data){
  if(!Number.isInteger(data.start))return data.messages||[];
  if(data.start>old.length)return null;
  if(data.prefix_sig!==undefined&&prefixSig(old.slice(0,data.start))!==data.prefix_sig)return null;
  return old.slice(0,data.start).concat(data.messages||[])
}

function idbConversationStore(){
  if(typeof indexedDB==='undefined')return null;
  let opening=null;
  const db=()=>opening||(opening=new Promise((resolve,reject)=>{
    const request=indexedDB.open('session-board-conversations',5);
    request.onupgradeneeded=()=>{
      const res=request.result;
      if(res.objectStoreNames.contains('conversations'))request.transaction.objectStore('conversations').clear();else res.createObjectStore('conversations')
    };
    request.onsuccess=()=>resolve(request.result);
    request.onerror=()=>reject(request.error)
  }));
  const run=(mode,work)=>db().then(handle=>new Promise((resolve,reject)=>{
    const tx=handle.transaction('conversations',mode),store=tx.objectStore('conversations');
    let result;
    Promise.resolve(work(store,value=>result=value)).catch(reject);
    tx.oncomplete=()=>resolve(result);
    tx.onerror=tx.onabort=()=>reject(tx.error)
  }));
  return{get:id=>run('readonly',(store,done)=>{const r=store.get(id);r.onsuccess=()=>done(r.result||null)}),
    put:(id,entry,limit)=>run('readwrite',store=>{
      store.put(entry,id);
      const all=store.openCursor(),seen=[];
      all.onsuccess=()=>{
        const cursor=all.result;
        if(cursor){
          seen.push([cursor.key,cursor.value?.savedAt||0]);
          cursor.continue();
          return
        }
        seen.sort((a,b)=>b[1]-a[1]);
        for(const [key] of seen.slice(limit))store.delete(key)
      }
    })}
}
