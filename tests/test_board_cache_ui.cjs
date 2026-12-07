const assert=require('node:assert/strict'),vm=require('node:vm');
const {legacy}=require('./harness/frontend.cjs');
const env={setTimeout};vm.createContext(env);
vm.runInContext(legacy('message-cache.js'),env);
vm.runInContext(legacy('usage.js'),env);

function memoryIndexedDB(){
  const conversations=new Map(),meta=new Map();
  let queue=Promise.resolve();
  const db={
    transaction(){
      const tx={},operations=[];
      const request=operation=>{
        const req={};
        operations.push(()=>{req.result=operation();req.onsuccess?.()});
        return req
      };
      tx.objectStore=name=>{
        const records=name==='meta'?meta:conversations;
        return {
          get:key=>request(()=>records.get(key)),
          put:(value,key)=>request(()=>records.set(key,value)),
          delete:key=>request(()=>records.delete(key)),
          openCursor(){
            let entries;
            let index=0;
            const req={};
            function step(){
              entries??=Array.from(records).sort(([a],[b])=>a.localeCompare(b));
              const pair=entries[index++];
              req.result=pair?{key:pair[0],value:pair[1],continue:()=>operations.push(step)}:null;
              req.onsuccess?.()
            }
            operations.push(step);
            return req
          },
        }
      };
      queue=queue.then(()=>{
        for(const operation of operations)operation();
        tx.oncomplete()
      });
      return tx
    },
  };
  return {
    conversations,meta,
    indexedDB:{open(){
      const request={result:db};
      queueMicrotask(()=>request.onsuccess());
      return request
    }},
  }
}

async function testProtectedCache(){
  const idb=memoryIndexedDB();
  const scope={indexedDB:idb.indexedDB};
  vm.createContext(scope);
  vm.runInContext(legacy('message-cache.js'),scope);
  const store=scope.idbConversationStore();
  let now=100;
  scope.Date={now:()=>++now};

  const cache=scope.createMessageCache(store,3);
  cache.save('opened',[],1,'a',{source:'prefetch'});
  cache.save('active',[],2,'b',{source:'active'});
  cache.save('ordinary',[],3,'c',{source:'prefetch'});
  const original=await store.get('opened');
  const diskBody=idb.conversations.get('opened');
  cache.touch('opened',{opened:true});
  const touched=await store.get('opened');
  assert.ok(touched.openedAt>original.savedAt);
  assert.equal(touched.accessedAt,touched.openedAt);
  assert.strictEqual(idb.conversations.get('opened'),diskBody,'touch only writes metadata');
  cache.peek('ordinary');
  cache.save('newest',[],4,'d',{source:'prefetch'});
  assert.equal(cache.peek('ordinary'),null,'background peek does not refresh eviction order');
  assert.equal(await store.get('ordinary'),null,'IndexedDB drops ordinary entries first too');
  const reopened=scope.createMessageCache(store,3);
  assert.equal((await reopened.load('opened')).openedAt,touched.openedAt);
  reopened.save('opened',[{text:'delta'}],5,'e',{source:'prefetch'});
  assert.equal(reopened.peek('opened').openedAt,touched.openedAt);
  assert.equal((await store.get('opened')).openedAt,touched.openedAt);

  const protectedCache=scope.createMessageCache(store,3);
  await protectedCache.load('opened');
  await protectedCache.load('active');
  protectedCache.save('other-active',[],1,'f',{source:'active'});
  protectedCache.save('overflow',[],1,'g',{source:'prefetch'});
  assert.equal(protectedCache.peek('overflow'),null);
  assert.equal(await store.get('overflow'),null,'an ordinary entry cannot evict any of three protected entries');
  protectedCache.touch('active',{opened:true});
  protectedCache.save('more-active',[],1,'h',{source:'active'});
  assert.equal(protectedCache.peek('opened'),null,'all-protected eviction uses the oldest access');
  assert.equal(await store.get('opened'),null);
  assert.ok(protectedCache.peek('active').openedAt,'a protective touch keeps the older entry');
  assert.ok((await store.get('active')).openedAt);

  idb.conversations.set('legacy',{messages:[],revision:0,stamp:'legacy',savedAt:5});
  idb.meta.set('legacy',{savedAt:1});
  assert.equal((await store.get('legacy')).savedAt,5,'legacy records remain readable');
}

async function testIncrementalCacheProtection(){
  const idb=memoryIndexedDB();
  let now=100;
  const scope={indexedDB:idb.indexedDB,Date:{now:()=>++now}};
  vm.createContext(scope);
  vm.runInContext(legacy('message-cache.js','computer-switch.js'),scope);
  const store=scope.idbConversationStore();
  const cache=scope.messageCache=scope.createMessageCache(store,3);
  const save=(id,revision,source)=>cache.save(id,[{text:String(revision)}],revision,String(revision),{source});
  save('opened',1,'user');
  save('running',1,'active');
  cache.touch('running',{opened:true});
  const runningOpenedAt=cache.peek('running').openedAt;
  let older='stopped';
  save(older,1,'active');

  for(let revision=2;revision<=4;revision++){
    const previousOpen=cache.openedAt('opened');
    const previousRunAccess=cache.peek('running').accessedAt;
    save('opened',revision,'user');
    save('running',revision,'active');
    save('ordinary',revision,'prefetch');
    save('other-'+revision,revision,'active');
    assert.equal(cache.peek(older),null,'the older protected item loses its slot');
    assert.equal(await store.get(older),null);
    assert.equal(cache.peek('ordinary'),null);
    assert.equal(await store.get('ordinary'),null);
    const opened=cache.peek('opened'),running=cache.peek('running');
    assert.ok(opened.openedAt>previousOpen);
    assert.equal(cache.openedAt('opened'),opened.savedAt,'the recent opens index follows user writes');
    assert.equal(opened.openedAt,opened.accessedAt);
    assert.ok(running.accessedAt>previousRunAccess);
    assert.equal(running.accessedAt,running.savedAt);
    assert.equal(running.openedAt,runningOpenedAt,'active updates do not invent a user visit');
    assert.equal((await store.get('opened')).accessedAt,opened.savedAt);
    assert.equal((await store.get('running')).accessedAt,running.savedAt);
    older='other-'+revision;
  }

  const previousAccess=cache.peek('opened').accessedAt;
  save('opened',5,'prefetch');
  assert.equal(cache.peek('opened').source,'user');
  assert.equal(cache.peek('opened').accessedAt,previousAccess);
  assert.equal((await store.get('opened')).source,'user');
  assert.equal((await store.get('opened')).accessedAt,previousAccess);
  cache.setSource(older,'prefetch');
  assert.equal(cache.peek(older).source,'prefetch','an unopened, formerly active entry can give up protection');
  assert.equal((await store.get(older)).source,'prefetch');

  cache.saveFor('peer','completed',[],1,'done',{source:'user'});
  const loads=[];
  const loadFor=cache.loadFor;
  cache.loadFor=(...args)=>{loads.push(args);return loadFor(...args)};
  let requests=0;
  const transport={request:async()=>{requests++;return {ok:false}}};
  await scope.prefetchBackgroundMessages('peer',transport,[{session_id:'completed',status:'completed',content_stamp:'done'}]);
  assert.deepEqual(loads,[],'a fresh user entry on a peer skips loadFor');
  assert.equal(requests,0);
  assert.equal(cache.peekFor('peer','completed').source,'user');
  assert.equal((await store.get('pc:peer:completed')).source,'user');
  await store.put('pc:peer:completed',{messages:[],revision:2,stamp:'done',savedAt:++now,source:'prefetch'},3);
  assert.equal((await store.get('pc:peer:completed')).source,'user','the IndexedDB write preserves user source even without memory metadata');
}

async function testFinishedSessionsReleasePrefetchSlots(){
  const idb=memoryIndexedDB();
  const calls=[];
  let now=1_800_000_000_000;
  const scope={indexedDB:idb.indexedDB,setTimeout,clearTimeout,prefetching:false,selected:null,
    Date:{now:()=>++now},document:{visibilityState:'visible'},fetchBoardJson:async path=>{
      calls.push(path);
      return {messages:[],revision:1,stamp:'new'}
    }};
  vm.createContext(scope);
  vm.runInContext(legacy('message-cache.js','sync.js'),scope);
  const store=scope.idbConversationStore();
  const cache=scope.messageCache=scope.createMessageCache(store,80);
  const finished=Array.from({length:80},(_,i)=>({session_id:'finished-'+i,status:'completed',content_stamp:'done'}));
  for(const task of [...finished].reverse())cache.save(task.session_id,[],1,'done',{source:'active'});
  assert.equal(cache.prefetchSlots(),0);

  scope.tasks=[...finished,{session_id:'unread',status:'completed',unread:true,content_stamp:'new'}];
  await scope.prefetchConversations();
  assert.deepEqual(calls,['/api/sessions/unread/messages'],'normal prefetch resumes in the first completed poll');
  assert.equal(cache.prefetchSlots(),80,'even completed entries outside the prefetch window release protection');
  assert.equal(cache.peek('unread').source,'prefetch');
  assert.equal((await store.get('unread')).source,'prefetch');
  assert.equal(idb.meta.size,80);
  assert.ok([...idb.meta.values()].every(entry=>entry.source==='prefetch'));
}

async function testBackgroundPrefetchUsesOneOrdinarySlot(){
  const idb=memoryIndexedDB();
  let now=100;
  const scope={indexedDB:idb.indexedDB,Date:{now:()=>++now}};
  vm.createContext(scope);
  vm.runInContext(legacy('message-cache.js','computer-switch.js'),scope);
  const store=scope.idbConversationStore();
  const cache=scope.messageCache=scope.createMessageCache(store,5);
  cache.saveFor('peer','third',[],1,'old',{source:'prefetch'});
  cache.saveFor('peer','first',[],1,'done',{source:'active'});
  cache.saveFor('peer','second',[],1,'done',{source:'active'});
  cache.save('third',[],1,'local',{source:'prefetch'});
  const requests=[];
  const transport={request:async path=>{
    requests.push(path);
    return {ok:true,json:async()=>({messages:[],revision:1,stamp:'done'})}
  }};
  const active=['first','second','third'].map(session_id=>({session_id,status:'running',content_stamp:'done'}));
  await scope.prefetchBackgroundMessages('peer',transport,active);
  assert.deepEqual(requests,[],'the third active session remains outside the message fetch window');
  assert.equal(cache.peekFor('peer','third').source,'active');
  assert.equal((await store.get('pc:peer:third')).source,'active');
  assert.equal(cache.peek('third').source,'prefetch','the source change only applies to the peer');
  assert.equal(cache.freeSlots(),1);

  const ordinary=['ordinary-first','ordinary-second'].map(session_id=>({session_id,status:'completed',content_stamp:'done'}));
  for(let round=0;round<4;round++)await scope.prefetchBackgroundMessages('other-peer',transport,ordinary);
  assert.deepEqual(requests,['/api/sessions/ordinary-first/messages'],'the same first ordinary session reserves the only slot each poll');
  assert.ok(cache.peekFor('other-peer','ordinary-first'));
  assert.ok(await store.get('pc:other-peer:ordinary-first'));
  assert.equal(cache.peekFor('other-peer','ordinary-second'),null);
  assert.equal(await store.get('pc:other-peer:ordinary-second'),null);
  assert.equal(cache.peekFor('peer','third').source,'active','ordinary writes cannot evict the promoted session');
  assert.equal((await store.get('pc:peer:third')).source,'active');
}

async function testColdDiskSourcesSynchronizeBeforePrefetch(){
  const idb=memoryIndexedDB();
  const scope={indexedDB:idb.indexedDB};
  vm.createContext(scope);
  vm.runInContext(legacy('message-cache.js','computer-switch.js'),scope);
  const store=scope.idbConversationStore();
  const cache=scope.messageCache=scope.createMessageCache(store,3);
  await store.put('pc:peer:third',{messages:[],revision:1,stamp:'old',savedAt:1,source:'prefetch'},3);
  for(const sid of ['first','second']){
    await store.put('pc:peer:'+sid,{messages:[],revision:1,stamp:'done',savedAt:2,source:'active'},3);
  }
  const thirdBody=idb.conversations.get('pc:peer:third');
  assert.equal(cache.freeSlots(),3);
  const requests=[];
  const transport={request:async path=>{
    requests.push(path);
    return {ok:true,json:async()=>({messages:[],revision:1,stamp:'done'})}
  }};
  const active=['first','second','third','uncached'].map(session_id=>({session_id,status:'running',content_stamp:'done'}));
  await scope.prefetchBackgroundMessages('peer',transport,active);
  assert.equal(cache.peekFor('peer','third'),null,'the third session stays disk-only');
  assert.equal(idb.meta.get('pc:peer:third').source,'active');
  assert.strictEqual(idb.conversations.get('pc:peer:third'),thirdBody,'sync only writes metadata');
  assert.equal(idb.meta.has('pc:peer:uncached'),false,'sync does not create an entry');

  await scope.prefetchBackgroundMessages('other',transport,[{session_id:'ordinary',status:'completed',content_stamp:'done'}]);
  assert.deepEqual(requests,['/api/sessions/ordinary/messages']);
  assert.equal((await store.get('pc:peer:third')).source,'active','the ordinary disk write cannot evict the promoted entry');
  assert.equal(idb.meta.has('pc:other:ordinary'),false,'the full disk evicts the incoming ordinary entry');
}

async function testDevicesShareOneOrdinarySlot(){
  const orders=[['foreground','peer-a'],['peer-a','foreground'],['peer-a','peer-b'],['peer-a','peer-b',true]];
  for(const [first,second,concurrent] of orders){
    const idb=memoryIndexedDB();
    const calls=[];
    const incoming=path=>{
      calls.push(path);
      return {messages:[],revision:1,stamp:'done'}
    };
    const scope={indexedDB:idb.indexedDB,setTimeout,clearTimeout,prefetching:false,selected:null,
      document:{visibilityState:'visible'},fetchBoardJson:async path=>incoming(path)};
    vm.createContext(scope);
    vm.runInContext(legacy('message-cache.js','sync.js','computer-switch.js'),scope);
    const store=scope.idbConversationStore();
    const cache=scope.messageCache=scope.createMessageCache(store,3);
    cache.save('opened',[],1,'opened',{source:'user'});
    cache.save('running',[],1,'running',{source:'active'});
    const task=id=>({session_id:id,status:'completed',content_stamp:'done'});
    scope.tasks=[task('foreground')];
    const transport={request:async path=>{
      const data=incoming(path);
      return {ok:true,json:async()=>data}
    }};
    const poll=id=>id==='foreground'?scope.prefetchConversations():scope.prefetchBackgroundMessages(id,transport,[task(id)]);
    const peek=id=>id==='foreground'?cache.peek(id):cache.peekFor(id,id);
    const diskKey=id=>id==='foreground'?id:'pc:'+id+':'+id;
    if(concurrent)await Promise.all([poll(first),poll(second)]);
    for(let round=0;round<4;round++){
      await poll(first);
      await poll(second);
      assert.ok(peek(first),'the first ordinary cache remains resident after both polls');
      assert.equal(peek(second),null);
    }
    assert.equal(cache.freeSlots(),0);
    assert.deepEqual(calls,['/api/sessions/'+first+'/messages']);
    assert.ok(await store.get(diskKey(first)));
    assert.equal(await store.get(diskKey(second)),null);
  }
}

async function testBoundedPrefetch(){
  const idb=memoryIndexedDB();
  const calls=[];
  const scope={indexedDB:idb.indexedDB,setTimeout,clearTimeout,prefetching:false,selected:null,document:{visibilityState:'visible'},
    Date:{now:()=>1_800_000_000_000},fetchBoardJson:async path=>{
      const id=path.split('/')[3];
      calls.push(id);
      return {messages:[],revision:2,stamp:'new'}
    }};
  vm.createContext(scope);
  vm.runInContext(legacy('message-cache.js','sync.js','task-row.js'),scope);
  const store=scope.idbConversationStore();
  const cache=scope.messageCache=scope.createMessageCache(store,80);
  const task=(session_id,fields={})=>({session_id,status:'completed',content_stamp:'new',...fields});
  const history=Array.from({length:80},(_,index)=>task('history-'+index,{prompt_at:1000-index}));
  const urgent=[task('running',{status:'running'}),task('waiting',{pending_approvals:1}),task('opened')];
  const unread=Array.from({length:12},(_,index)=>task('unread-'+index,{unread:true}));
  scope.tasks=[...history].reverse().concat(unread,urgent);
  cache.save('opened',[],1,'old',{source:'prefetch'});
  cache.touch('opened',{opened:true});
  for(let i=0;i<39;i++)cache.saveFor('peer','old-'+i,[],1,'old',{source:'prefetch'});
  for(let round=0;round<4;round++)await scope.prefetchConversations();
  assert.deepEqual(calls,['opened','running','waiting',...unread.map(t=>t.session_id),...history.slice(0,17).map(t=>t.session_id)]);
  assert.equal(idb.conversations.size,71);
  assert.equal(cache.peek('opened').stamp,'new');
  assert.equal((await store.get('opened')).openedAt,cache.peek('opened').openedAt);
  assert.equal(cache.peek('running').source,'active');
  assert.equal((await store.get('waiting')).source,'active');
  assert.equal(cache.peek('history-0').source,'prefetch');

  scope.tasks=history;
  calls.length=0;
  for(let round=0;round<4;round++)await scope.prefetchConversations();
  assert.deepEqual(calls,history.slice(17,24).map(t=>t.session_id),'ordinary history stops at a stable window of 24');
  assert.ok(cache.peek('opened'));
  assert.ok(await store.get('opened'));

  for(let i=0;i<76;i++)cache.saveFor('peer','active-'+i,[],1,'active',{source:'active'});
  calls.length=0;
  for(let round=0;round<4;round++)await scope.prefetchConversations();
  assert.deepEqual(calls,['history-0'],'ordinary prefetch fits the one slot left by protected entries');
  assert.ok(cache.peek('opened'));
  assert.ok(await store.get('opened'));
}

(async()=>{
  const saved=new Map(),store={get:async id=>saved.get(id)||null,put:async(id,entry)=>{saved.set(id,entry)}};
  const cache=env.createMessageCache(store,2);
  assert.equal(cache.peek('a'),null);
  cache.save('a',[{text:'1'}],1);cache.save('b',[{text:'2'}],1);cache.save('c',[{text:'3'}],1);
  assert.equal(cache.peek('a'),null,'memory keeps only the most recent sessions');
  assert.equal(cache.peek('c').messages[0].text,'3');
  assert.equal((await cache.load('a')).messages[0].text,'1','an evicted session comes back from browser storage');
  const lru=env.createMessageCache(null,2);
  lru.save('first',[],1);
  lru.save('second',[],1);
  assert.ok(lru.peek('first'));
  lru.save('third',[],1);
  assert.equal(lru.peek('first'),null,'peeking does not move the oldest entry behind the second');
  const fresh=env.createMessageCache(store,2);
  assert.equal((await fresh.load('b')).revision,1,'a reloaded page still has the conversation');
  let scope='pc:one:';
  env.activeComputerScope=()=>scope;
  const pending=new Map(),reads=[];
  const scoped=env.createMessageCache({get:key=>new Promise(resolve=>{reads.push(key);pending.set(key,resolve)})},2);
  const prefetch=scoped.load('same');
  const detail=scoped.load('same');
  scoped.touch('same',{opened:true});
  scope='pc:two:';
  assert.equal(scoped.openedAt('same'),0,'opens are scoped to their device');
  const other=scoped.load('same');
  await Promise.resolve();
  assert.deepEqual(reads,['pc:one:same','pc:two:same'],'intent and detail share a disk read only on the same computer');
  scoped.saveFor('one','same',[],3,'latest');
  pending.get('pc:one:same')({messages:[],revision:2,stamp:'old'});
  pending.get('pc:two:same')({messages:[],revision:1,stamp:'other'});
  assert.equal((await prefetch).stamp,'latest','a late disk read cannot replace a newer cache write');
  assert.equal((await detail).stamp,'latest');
  assert.ok((await detail).openedAt,'saving during a disk read preserves a recent open');
  assert.equal((await other).stamp,'other');
  delete env.activeComputerScope;
  const broken=env.createMessageCache({get:async()=>{throw Error('blocked')},put:()=>{throw Error('blocked')}},2);
  broken.save('x',[],0);assert.equal((await broken.load('y')),null);assert.equal(broken.peek('x').revision,0);
  const now=1000000;
  assert.equal(env.resetIn(now+30,now),'1 分钟后重置');
  assert.equal(env.resetIn(now+45*60,now),'45 分钟后重置');
  assert.equal(env.resetIn(now+3*3600+12*60,now),'3 小时 12 分后重置');
  assert.equal(env.resetIn(now+4*86400+5*3600,now),'4 天 5 小时后重置');
  assert.equal(env.resetIn(now-5,now),'即将重置');
  await testProtectedCache();
  await testIncrementalCacheProtection();
  await testFinishedSessionsReleasePrefetchSlots();
  await testBackgroundPrefetchUsesOneOrdinarySlot();
  await testColdDiskSourcesSynchronizeBeforePrefetch();
  await testDevicesShareOneOrdinarySlot();
  await testBoundedPrefetch();
  console.log('board cache ui ok');
})().catch(e=>{console.error(e);process.exit(1)});
{
  const env2={};vm.createContext(env2);
  vm.runInContext(legacy('task-row.js'),env2);
  const running={session_id:'a',status:'running',prompt_at:100,last_activity_at:900};
  const done={session_id:'b',status:'completed',prompt_at:200,last_activity_at:300};
  const order=()=>[running,done].sort((x,y)=>env2.promptTime(y)-env2.promptTime(x)).map(t=>t.session_id).join('');
  assert.equal(order(),'ba','sorted by when the message was sent, not by activity');
  running.last_activity_at=5000;assert.equal(order(),'ba','a busy running session does not jump ahead');
  assert.equal(env2.promptTime({status:'running',turn_started_at:50,created_at:10,last_activity_at:999}),50,'older running sessions use their turn start');
  assert.equal(env2.promptTime({status:'completed',last_activity_at:70}),70);
  console.log('list order ok');
}
