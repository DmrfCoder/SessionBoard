const assert=require('node:assert/strict'),vm=require('node:vm');
const {legacy}=require('./harness/frontend.cjs');
const code=legacy('prompt-drafts.js');
const env={Map,Set,Array,Object,Promise,Error,Uint8Array,ArrayBuffer,Date,Blob,File:typeof File==='function'?File:undefined};
vm.createContext(env);
vm.runInContext(code,env);
function storage(){const data=new Map();return{data,getItem:k=>data.has(k)?data.get(k):null,setItem:(k,v)=>data.set(k,String(v)),removeItem:k=>data.delete(k)}}
{
  const s=storage(),drafts=env.createDraftStore(s,'d:');
  drafts.save('A','写给 A 的话');
  assert.equal(drafts.load('A'),'写给 A 的话');
  assert.equal(drafts.load('B'),'','another session must not see A\'s draft');
  drafts.save('B','B 的草稿');assert.equal(drafts.load('A'),'写给 A 的话');
  drafts.save('A','');assert.equal(drafts.load('A'),'','sending clears only that session');
  assert.equal(s.data.has('d:A'),false);assert.equal(drafts.load('B'),'B 的草稿');
}
{
  const s=storage();env.createDraftStore(s,'d:').save('A','刷新前');
  assert.equal(env.createDraftStore(s,'d:').load('A'),'刷新前','drafts survive a page reload');
}
{
  const broken={getItem(){throw Error('blocked')},setItem(){throw Error('blocked')},removeItem(){throw Error('blocked')}};
  const drafts=env.createDraftStore(broken,'d:');drafts.save('A','仅内存');
  assert.equal(drafts.load('A'),'仅内存','blocked storage falls back to memory');
  assert.equal(env.createDraftStore(null,'d:').load('A'),'');
}

// Photo draft store + IndexedDB persistence tests
class FakeIDB {
  constructor({failOpen=false}={}) { this.failOpen=failOpen; this.dbs=new Map(); }
  raw(dbName='session-board-photo-drafts',storeName='photo_drafts'){
    return this.dbs.get(dbName)?.get(storeName)||new Map();
  }
  open(dbName){
    const req={result:null,error:null,onupgradeneeded:null,onsuccess:null,onerror:null};
    queueMicrotask(()=>{
      if(this.failOpen){req.error=new Error('blocked');req.onerror?.({target:req});return}
      let stores=this.dbs.get(dbName);
      const isNew=!stores;
      if(!stores){stores=new Map();this.dbs.set(dbName,stores)}
      const db={
        objectStoreNames:{contains:n=>stores.has(n)},
        onversionchange:null,
        close(){},
        createObjectStore(n){if(!stores.has(n))stores.set(n,new Map());return{}},
        transaction(storeName){
          const table=stores.get(storeName);
          const tx={oncomplete:null,onerror:null,onabort:null};
          let pending=0,failed=false,scheduled=false;
          const finish=()=>{
            if(failed||pending>0||scheduled)return;
            scheduled=true;
            setTimeout(()=>{if(!failed&&pending===0)tx.oncomplete?.({target:tx});else scheduled=false},0);
          };
          const op=(opReq,fn)=>{
            pending++;
            queueMicrotask(()=>{
              try{opReq.result=fn();opReq.onsuccess?.({target:opReq})}
              catch(err){failed=true;opReq.error=err;opReq.onerror?.({target:opReq});tx.error=err;tx.onerror?.({target:tx})}
              finally{pending--;finish()}
            });
            return opReq;
          };
          tx.objectStore=()=>({
            get:k=>op({result:undefined,error:null,onsuccess:null,onerror:null},()=>table.get(k)),
            put:(v,k)=>op({result:undefined,error:null,onsuccess:null,onerror:null},()=>{
              if(Array.isArray(v?.items))for(const it of v.items)if(typeof Blob==='function'&&it instanceof Blob)throw Error('raw Blob');
              table.set(k,v);return k
            }),
            delete:k=>op({result:undefined,error:null,onsuccess:null,onerror:null},()=>{table.delete(k)}),
            openCursor(){
              const opReq={result:null,error:null,onsuccess:null,onerror:null};
              const entries=[...table.entries()];
              let i=0;
              const step=()=>op(opReq,()=>{if(i>=entries.length)return null;const [key,value]=entries[i++];return{key,value,continue:()=>step()}});
              step();
              return opReq;
            }
          });
          return tx;
        }
      };
      req.result=db;
      if(isNew)req.onupgradeneeded?.({target:req});
      req.onsuccess?.({target:req});
    });
    return req;
  }
}

function fakeUrlApi(){
  let seq=0;
  const revoked=[];
  const live=new Map();
  return{
    revoked,live,
    api:{
      createObjectURL(blob){const u='blob:photo-draft/'+(++seq);live.set(u,blob);return u},
      revokeObjectURL(u){revoked.push(u);live.delete(u)}
    }
  };
}

(async()=>{
  assert.equal(typeof env.idbPhotoDraftStore,'function','idbPhotoDraftStore must be defined');
  assert.equal(typeof env.createPhotoDraftStore,'function','createPhotoDraftStore must be defined');
  assert.equal(env.idbPhotoDraftStore(null),null,'missing indexedDB returns null');

  const idb=new FakeIDB();
  const urlEnv=fakeUrlApi();
  const store1=env.idbPhotoDraftStore(idb);
  const drafts1=env.createPhotoDraftStore(store1,{URL:urlEnv.api,maxSessions:2});

  const pngBytes=Uint8Array.from([0x89,0x50,0x4e,0x47,1,2,3,4]);
  const fileA=new Blob([pngBytes],{type:'image/png'});
  fileA.name='shot-a.png';
  const urlA=urlEnv.api.createObjectURL(fileA);
  await drafts1.persist('sess-A',[{file:fileA,type:'image/png',url:urlA}]);
  await new Promise(r=>setTimeout(r,20));

  // Synchronous hit in memory returns shallow copy with same live URL
  const hitA=drafts1.restore('sess-A');
  assert.equal(hitA.length,1);
  assert.equal(hitA[0].url,urlA);
  assert.equal(urlEnv.revoked.length,0);

  // Verify IndexedDB stores Uint8Array bytes, not raw Blobs
  const rawEntry=idb.raw().get('sess-A');
  assert.ok(rawEntry&&Array.isArray(rawEntry.items)&&rawEntry.items.length===1);
  assert.ok(rawEntry.items[0].bytes instanceof Uint8Array);
  assert.equal(rawEntry.items[0].name,'shot-a.png');
  assert.equal(rawEntry.items[0].type,'image/png');

  // LRU eviction beyond maxSessions=2 revokes oldest session's URLs
  const fB=new Blob([Uint8Array.from([1,2])],{type:'image/jpeg'});fB.name='b.jpg';
  const uB=urlEnv.api.createObjectURL(fB);
  const fC=new Blob([Uint8Array.from([3,4])],{type:'image/webp'});fC.name='c.webp';
  const uC=urlEnv.api.createObjectURL(fC);
  drafts1.stash('sess-B',[{file:fB,type:'image/jpeg',url:uB}]);
  drafts1.stash('sess-C',[{file:fC,type:'image/webp',url:uC}]);
  assert.deepEqual(urlEnv.revoked,[urlA],'evicting oldest session revokes its blob URL');

  // Simulate full page reload: brand-new createPhotoDraftStore over same FakeIDB
  const urlEnv2=fakeUrlApi();
  const drafts2=env.createPhotoDraftStore(env.idbPhotoDraftStore(idb),{URL:urlEnv2.api});
  let asyncLoaded=null;
  const syncRes=drafts2.restore('sess-A',loaded=>{asyncLoaded=loaded});
  assert.equal(syncRes.length,0,'cold reload returns [] synchronously before IDB finishes');
  await new Promise(r=>setTimeout(r,30));
  assert.ok(Array.isArray(asyncLoaded)&&asyncLoaded.length===1,'IDB restores saved photo draft');
  assert.equal(asyncLoaded[0].file.name,'shot-a.png');
  assert.equal(asyncLoaded[0].type,'image/png');
  assert.match(asyncLoaded[0].url,/^blob:photo-draft\//);
  assert.deepEqual(new Uint8Array(await asyncLoaded[0].file.arrayBuffer()),pngBytes);

  // Clear with {revoke: false} removes from memory & IDB WITHOUT revoking URL (for optimistic handoff)
  drafts2.clear('sess-A',{revoke:false});
  await new Promise(r=>setTimeout(r,20));
  assert.equal(urlEnv2.revoked.length,0,'revoke:false preserves live blob URL for optimistic message');
  assert.equal(idb.raw().has('sess-A'),false,'IDB entry deleted on clear');

  // Stale persist race: clear() before slow arrayBuffer() resolves must NOT resurrect deleted entry in IDB
  let releaseRead;
  const slowFile={name:'slow.png',type:'image/png',arrayBuffer:()=>new Promise(res=>{releaseRead=()=>res(pngBytes.buffer)})};
  const slowUrl=urlEnv2.api.createObjectURL(fileA);
  const persistPromise=drafts2.persist('sess-race',[{file:slowFile,type:'image/png',url:slowUrl}]);
  drafts2.clear('sess-race',{revoke:true});
  assert.ok(urlEnv2.revoked.includes(slowUrl),'revoke:true revokes cleared URL');
  releaseRead();
  await persistPromise;
  await new Promise(r=>setTimeout(r,20));
  assert.equal(idb.raw().has('sess-race'),false,'stale persist must not resurrect cleared key in IDB');

  // IDB maxSessions pruning evicts oldest entries
  const pruneIdb=new FakeIDB();
  const pruneStore=env.idbPhotoDraftStore(pruneIdb);
  await pruneStore.put('k1',[{bytes:pngBytes,name:'1.png',type:'image/png'}],2);
  await new Promise(r=>setTimeout(r,5));
  await pruneStore.put('k2',[{bytes:pngBytes,name:'2.png',type:'image/png'}],2);
  await new Promise(r=>setTimeout(r,5));
  await pruneStore.put('k3',[{bytes:pngBytes,name:'3.png',type:'image/png'}],2);
  await new Promise(r=>setTimeout(r,20));
  assert.equal(pruneIdb.raw().size,2,'maxSessions=2 prunes oldest IDB entry');
  assert.equal(pruneIdb.raw().has('k1'),false);
  assert.equal(pruneIdb.raw().has('k3'),true);

  // Blocked IDB fails gracefully
  const blockedDrafts=env.createPhotoDraftStore(env.idbPhotoDraftStore(new FakeIDB({failOpen:true})),{URL:urlEnv2.api});
  const uMem=urlEnv2.api.createObjectURL(fB);
  await blockedDrafts.persist('sess-X',[{file:fB,type:'image/jpeg',url:uMem}]);
  assert.equal(blockedDrafts.restore('sess-X').length,1,'blocked IDB falls back to memory');

  console.log('prompt drafts ok');
})().catch(err=>{console.error(err);process.exit(1)});
