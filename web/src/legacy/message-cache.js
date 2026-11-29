// Conversation cache: in memory and in IndexedDB, merged with partial /messages replies.

function computerCacheScope(compId){
  if(!compId||compId==='local')return '';
  return 'pc:'+compId+':';
}

// Conversations already opened render at once; later reads fetch only what changed.
function createMessageCache(store,limit){
  const memory=new Map();
  const scopedKey=id=>(typeof activeComputerScope==='function'?activeComputerScope():'')+id;
  const scopedKeyFor=(compId,id)=>computerCacheScope(compId)+id;
  function remember(key,entry){
    memory.delete(key);
    memory.set(key,entry);
    while(memory.size>limit)memory.delete(memory.keys().next().value)
  }
  async function loadByKey(key){
    if(memory.has(key))return memory.get(key);
    try{
      const entry=await store?.get(key);
      if(entry&&Array.isArray(entry.messages)&&!memory.has(key))remember(key,entry);
      return memory.get(key)||null
    }catch(e){return null}
  }
  function saveByKey(key,messages,revision,stamp=null){
    const entry={messages,revision,stamp,savedAt:Date.now()};
    remember(key,entry);
    try{store?.put(key,entry,limit)?.catch?.(()=>{})}catch(e){}
  }
  return{
    peek(id){return memory.get(scopedKey(id))||null},
    peekFor(compId,id){return memory.get(scopedKeyFor(compId,id))||null},
    load(id){return loadByKey(scopedKey(id))},
    loadFor(compId,id){return loadByKey(scopedKeyFor(compId,id))},
    save(id,messages,revision,stamp=null){
      const scope=typeof activeComputerScope==='function'?activeComputerScope():'';
      if(!scope&&typeof Tatai!=='undefined'&&Tatai.net?.isRelay&&Tatai.computers)return;
      saveByKey(scope+id,messages,revision,stamp)
    },
    saveFor(compId,id,messages,revision,stamp=null){saveByKey(scopedKeyFor(compId,id),messages,revision,stamp)},
  }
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
  if(data&&data.unchanged===true&&Number.isInteger(data.start)&&data.start===old.length)return old;
  if(!Number.isInteger(data.start))return data.messages||[];
  if(data.start>old.length)return null;
  if(data.prefix_sig!==undefined&&prefixSig(old.slice(0,data.start))!==data.prefix_sig)return null;
  return old.slice(0,data.start).concat(data.messages||[])
}

function idbConversationStore(){
  if(typeof indexedDB==='undefined')return null;
  let opening=null;
  const db=()=>opening||(opening=new Promise((resolve,reject)=>{
    const request=indexedDB.open('session-board-conversations',6);
    request.onupgradeneeded=()=>{
      const res=request.result;
      const hadConv=res.objectStoreNames.contains('conversations');
      const conv=hadConv?request.transaction.objectStore('conversations'):res.createObjectStore('conversations');
      if(!res.objectStoreNames.contains('meta')){
        const meta=res.createObjectStore('meta');
        if(hadConv&&typeof conv.openKeyCursor==='function'){
          const kc=conv.openKeyCursor();
          kc.onsuccess=()=>{
            const c=kc.result;
            if(!c)return;
            meta.put({savedAt:1},c.key);
            c.continue()
          }
        }
      }
    };
    request.onsuccess=()=>resolve(request.result);
    request.onerror=()=>reject(request.error)
  }));
  const run=(stores,mode,work)=>db().then(handle=>new Promise((resolve,reject)=>{
    const tx=handle.transaction(stores,mode);
    let result;
    Promise.resolve(work(tx,value=>result=value)).catch(reject);
    tx.oncomplete=()=>resolve(result);
    tx.onerror=tx.onabort=()=>reject(tx.error)
  }));
  return{
    get:id=>run('conversations','readonly',(tx,done)=>{
      const r=tx.objectStore('conversations').get(id);
      r.onsuccess=()=>done(r.result||null)
    }),
    put:(id,entry,limit)=>run(['conversations','meta'],'readwrite',tx=>{
      const conv=tx.objectStore('conversations'),meta=tx.objectStore('meta');
      const savedAt=Number(entry?.savedAt)||Date.now();
      conv.put(entry,id);
      meta.put({savedAt},id);
      const all=meta.openCursor(),seen=[];
      all.onsuccess=()=>{
        const cursor=all.result;
        if(cursor){
          seen.push([cursor.key,cursor.value?.savedAt||0]);
          cursor.continue();
          return
        }
        if(seen.length<=limit)return;
        seen.sort((a,b)=>b[1]-a[1]);
        for(const [key] of seen.slice(limit)){
          meta.delete(key);
          conv.delete(key)
        }
      }
    })
  }
}
