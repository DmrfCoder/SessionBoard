// The open conversation keeps up with the board: no stale-cache lockout, no out-of-order replies,
// no hung request, an immediate refresh on return, a visible sync state, pushed changes.
const assert=require('node:assert/strict'),vm=require('node:vm');
const {getEventListeners}=require('node:events');
const {legacy}=require('./harness/frontend.cjs');
const code=legacy('api.js','message-cache.js','sync.js','live-updates.js','live-updates-bindings.js');
const tick=()=>new Promise(r=>setTimeout(r,0));

function fixture(responses){
  const calls=[],saved=[],listeners={},docListeners={};
  const scope={TextEncoder,setTimeout,clearTimeout,AbortController,Date,Promise,Error,Number,boardBase:'',
    selected:'s1',selectionGeneration:1,serverMessages:[],shownRevision:-1,draft:null,tasks:[{session_id:'s1',content_stamp:'9:completed'}],
    pendingRead:false,messages:{replaceChildren(){}},empty:()=>null,optimisticItems:()=>[],renderConversation(opts){scope.renders++;scope.renderOptions.push(opts)},renders:0,renderOptions:[],
    messageCache:{save:(...a)=>saved.push(a)},markRead(){},boardPath:p=>p,
    $:()=>scope.syncEl,syncEl:{hidden:true,textContent:'',classList:{toggle(){}}},
    document:{visibilityState:'visible',addEventListener:(n,f)=>docListeners[n]=f},addEventListener:(n,f)=>listeners[n]=f,
    questionLoading:false,questionConnected:true,questionGroups:[],renderQuestions(){},
    refreshCalls:0,refresh(){scope.refreshCalls++},
    fetch:(url,options={})=>{calls.push(url);const next=responses.shift();return new Promise((resolve,reject)=>{
      const watchAbort=fail=>options.signal?.addEventListener('abort',()=>fail(Object.assign(Error('aborted'),{name:'AbortError'})),{once:true});
      if(next==='hang'){watchAbort(reject);return}
      if(next==='hang-body'){resolve({ok:true,text:()=>new Promise((_,fail)=>watchAbort(fail))});return}
      const answer=()=>next instanceof Error?reject(next):resolve({ok:true,json:async()=>next,text:async()=>JSON.stringify(next)});
      if(next?.delay)setTimeout(answer,next.delay);else answer()})}};
  vm.createContext(scope);
  vm.runInContext('var shownStamp=null,messagesAbort=null,messagesBusy=null,messagesAgain=false,fullReload=false,syncFailed=false,staleSince=0,lastMessagesAt=0,messagesLoading=false,sessionInitialSyncPending=false,liveEvents=false,pollTimer=null,kickTimer=null,eventSource=null;',scope);
  vm.runInContext(code,scope);
  return {scope,calls,saved,listeners,docListeners};
}

(async()=>{
  {
    const {scope}=fixture([]);
    assert.deepEqual(scope.mergeMessages([1,2,3],{messages:[9]}),[9],'a full reply replaces');
    assert.deepEqual(scope.mergeMessages([1,2,3],{start:1,messages:[7,8]}),[1,7,8],'a partial reply splices from its start');
    assert.equal(scope.mergeMessages([1],{start:4,messages:[]}),null,'a reply starting past what we hold is not usable');
    const cached=[{role:'user',text:'hi'},{role:'assistant',text:'ok',phase:'final_answer'}];
    assert.equal(scope.mergeMessages(cached,{unchanged:true,start:2,total:2,messages:[]}),cached,'unchanged reply keeps cached messages intact');
    assert.equal(scope.mergeMessages(cached,{unchanged:true,start:3,total:3,messages:[]}),null,'unchanged reply with mismatched length falls back to full reload');
  }
  {
    // A cached copy claiming a higher revision than the board must not block the board's real content.
    const {scope,saved}=fixture([{messages:[{role:'user',text:'a'},{role:'assistant',text:'b'}],revision:5,stamp:'9:completed'}]);
    scope.shownRevision=999;
    await scope.refreshMessages();
    assert.equal(scope.serverMessages.length,2);
    assert.equal(scope.shownRevision,5);
    assert.equal(vm.runInContext('shownStamp',scope),'9:completed');
    assert.equal(saved.at(-1)[3],'9:completed','the cache remembers which board state it holds');
    assert.equal(saved.at(-1)[4].source,'user','the foreground network response is protected');
  }
  {
    // Requests made while one is in flight run after it, one at a time: replies cannot cross.
    const {scope,calls}=fixture([{messages:[{role:'user',text:'a'}],revision:3,stamp:'1:running',delay:20},
      {start:0,messages:[{role:'user',text:'a'},{role:'assistant',text:'b'}],revision:5,stamp:'2:completed'}]);
    const first=scope.refreshMessages();scope.refreshMessages();scope.refreshMessages();
    await tick();assert.equal(calls.length,1,'only one request at a time');
    await first;
    assert.deepEqual(calls,['/api/sessions/s1/messages?tail=40&pv=3','/api/sessions/s1/messages?since=1&ws=0&max_delta=80&tail_fallback=40&rev=3&stamp=1%3Arunning&pv=3']);
    assert.equal(scope.serverMessages.length,2);
    assert.equal(vm.runInContext('shownStamp',scope),'2:completed');
  }
  {
    // A hung request gives up instead of stalling every later refresh.
    const {scope}=fixture(['hang']);
    const started=Date.now();
    await assert.rejects(scope.fetchBoardJson('/x',{},30));
    assert.ok(Date.now()-started<1000);
  }
  {
    const {scope}=fixture(['hang-body']);
    const outer=new AbortController();
    await assert.rejects(scope.fetchBoardJson('/x',{signal:outer.signal},30),{name:'AbortError'},
      'the deadline applies after headers while the JSON body is pending');
    assert.equal(getEventListeners(outer.signal,'abort').length,0);
  }
  {
    for(const [base,budget] of [['',8000],['/condex-mini',20000]]){
      const {scope}=fixture(['hang']);
      scope.boardBase=base;
      let activeDeadline;
      scope.setTimeout=(abort,ms)=>{activeDeadline={abort,ms};return 1};
      scope.clearTimeout=()=>{activeDeadline=null};
      const read=scope.fetchBoardJson('/x');
      const decline=assert.rejects(read,{name:'AbortError'});
      assert.equal(activeDeadline.ms,budget,'the read budget depends on whether a gateway serves the page');
      activeDeadline.abort();
      await decline;
      assert.equal(activeDeadline,null);
    }
  }
  {
    const {scope}=fixture(['hang-body',{connected:true,pending:[]}]);
    let abortRead;
    scope.setTimeout=abort=>{abortRead=abort;return 1};
    scope.clearTimeout=()=>{abortRead=null};
    const first=scope.refreshQuestions();
    await tick();
    assert.equal(typeof abortRead,'function','refreshing questions uses a bounded read');
    abortRead();
    await first;
    const second=scope.refreshQuestions();
    await second;
    assert.equal(scope.questionLoading,false,'a timed-out questions read does not lock out subsequent refreshes');
  }
  {
    const {scope}=fixture([{ok:true},'hang-body']);
    const outer=new AbortController();
    assert.equal((await scope.fetchBoardJson('/x',{signal:outer.signal})).ok,true);
    assert.equal(getEventListeners(outer.signal,'abort').length,0);
    const pendingRead=scope.fetchBoardJson('/x',{signal:outer.signal});
    const decline=assert.rejects(pendingRead,{name:'AbortError'});
    await tick();
    outer.abort();
    await decline;
    assert.equal(getEventListeners(outer.signal,'abort').length,0);
  }
  {
    // Failure is shown, and the open conversation says when it is behind the list.
    const {scope}=fixture([Error('offline')]);
    scope.serverMessages=[{role:'user',text:'a'}];scope.shownRevision=1;
    await scope.refreshMessages();
    assert.equal(scope.syncEl.textContent,'同步失败，正在重试…');
    assert.equal(scope.syncEl.hidden,false);
    vm.runInContext('syncFailed=false;shownStamp="8:running";staleSince=Date.now()-5000',scope);
    assert.equal(scope.syncText(),'正在同步最新内容…');
    vm.runInContext('shownStamp="9:completed"',scope);
    assert.equal(scope.syncText(),'','caught up: no notice');

    // Opening a session shows loading indicator in #sync-state while fresh messages are fetching, then hides on arrival
    let resolveFresh;
    const loadingFix = fixture([new Promise(r => { resolveFresh = r; })]);
    vm.runInContext('sessionInitialSyncPending=true', loadingFix.scope);
    const loadingPromise = loadingFix.scope.refreshMessages();
    assert.equal(loadingFix.scope.syncEl.hidden, false, 'loading pill must appear while fetching fresh messages on open');
    assert.equal(loadingFix.scope.syncEl.textContent, '正在加载最新消息…');
    resolveFresh({revision: 2, stamp: '9:completed', messages: [{role: 'user', text: 'hi'}]});
    await loadingPromise;
    assert.equal(loadingFix.scope.syncEl.hidden, true, 'loading pill must hide once fresh messages land');
  }
  {
    // Returning to the page refreshes at once; pushed events refresh too, including after a reconnect.
    const {scope,docListeners,listeners}=fixture([]);
    const timers=new Set();
    scope.setTimeout=(fn,ms)=>{const handle={fn,ms};timers.add(handle);return handle};
    scope.clearTimeout=handle=>timers.delete(handle);
    const pending=ms=>[...timers].find(handle=>handle.ms===ms);
    const fire=ms=>{const handle=pending(ms);assert.ok(handle);timers.delete(handle);handle.fn()};
    let source;scope.EventSource=function(url){source=this;this.url=url;this.readyState=1;this.close=()=>{}};
    scope.connectEvents();
    assert.equal(source.url,'/api/events');
    source.onmessage({data:'1.1'});
    assert.equal(pending(120),undefined);
    assert.equal(scope.refreshCalls,0,'the first event only tells the current version');
    assert.equal(vm.runInContext('liveEvents',scope),true);
    source.onmessage({data:'1.2'});fire(120);
    assert.equal(scope.refreshCalls,1,'a change refreshes');
    source.onerror();
    assert.equal(vm.runInContext('liveEvents',scope),true,'a stream error starts a grace period');
    assert.ok(pending(5000));
    assert.equal(pending(3000),undefined);
    source.onmessage({data:'1.2'});
    assert.equal(pending(5000),undefined,'recovery cancels the grace period');
    fire(120);
    assert.equal(scope.refreshCalls,2,'recovered stream probes changes even at the same version');
    source.onerror();fire(5000);
    assert.equal(vm.runInContext('liveEvents',scope),false,'a sustained error falls back to quick polling');
    assert.ok(pending(3000));
    source.onmessage({data:'1.3'});fire(120);
    assert.equal(scope.refreshCalls,3,'a changed version after reconnect refreshes once');
    assert.equal(pending(3000),undefined);
    docListeners.visibilitychange();listeners.focus();listeners.pageshow();await tick();
    assert.equal(scope.refreshCalls,4,'returning to the page refreshes once');
  }
  {
    // Cold open in relay mode: awaits async IndexedDB hydration (pendingCacheLoad) before sending /messages,
    // so the very first network call asks only for incremental delta (?since=&rev=&stamp=), and skips network
    // completely when the task is completed with an unchanged content_stamp.
    const {scope,calls}=fixture([{unchanged:true,start:2,total:2,messages:[],revision:7,stamp:'99:running'}]);
    scope.Tatai={net:{isRelay:true}};
    scope.tasks=[{session_id:'s1',status:'running',content_stamp:'100:running'}];
    let resolveCache;
    vm.runInContext('var pendingCacheLoad=null;',scope);
    scope.pendingCacheLoad={
      id:'s1',
      generation:1,
      promise:new Promise(r=>{resolveCache=r}).then(()=>{
        scope.serverMessages=[{role:'user',text:'old-1'},{role:'assistant',text:'old-2',phase:'final_answer'}];
        scope.shownRevision=7;
        vm.runInContext('shownStamp="99:running"',scope);
      }),
    };
    const p=scope.refreshMessages();
    await tick();
    assert.equal(calls.length,0,'relay cold open must wait briefly for pendingCacheLoad before issuing full reload');
    resolveCache();
    await p;
    assert.deepEqual(calls,['/api/sessions/s1/messages?since=2&ws=0&max_delta=80&tail_fallback=40&rev=7&stamp=99%3Arunning&pv=3'],'first network call after IDB hydrate must request incremental delta with rev & stamp');
    assert.equal(scope.serverMessages.length,2,'unchanged reply keeps cached messages intact');

    // Completed task with matching stamp & no local pending items skips network fetch entirely.
    calls.length=0;
    scope.tasks=[{session_id:'s1',status:'completed',content_stamp:'99:completed'}];
    vm.runInContext('shownStamp="99:completed"',scope);
    await scope.refreshMessages();
    assert.equal(calls.length,0,'completed conversation with matching cached stamp must skip redundant /messages fetch');
  }
  {
    const {scope,calls}=fixture([]);
    scope.tasks=[{session_id:'s1',status:'completed',content_stamp:'done'}];
    scope.serverMessages=[];
    scope.shownRevision=0;
    vm.runInContext('shownStamp="done"',scope);
    await scope.refreshMessages();
    assert.equal(calls.length,0,'an empty conversation can have a fresh cache');
  }
  {
    const {scope}=fixture([]);
    scope.messageCache=scope.createMessageCache(null,80);
    const done={session_id:'s1',status:'completed'};
    assert.equal(scope.prefetchPriority(done),2);
    assert.equal(scope.prefetchPriority({...done,unread:true}),0);
    assert.equal(scope.prefetchPriority(done,new Set(['s1'])),2);
    assert.equal(scope.prefetchPriority({...done,last_activity_at:Date.now()/1000-119}),2);
    for(const fields of [{status:'running'},{status:'launching'},{team:{status:'running'}},
      {pending_outbox:[{}]},{needs_approval:true},{pending_approvals:1},{awaiting:'question'},{needs_input:true},{pinned:true}]){
      assert.equal(scope.prefetchPriority({...done,...fields}),1,JSON.stringify(fields));
    }
    scope.messageCache.touch('s1',{opened:true});
    assert.equal(scope.prefetchPriority(done),2);
  }
  {
    const {scope,calls}=fixture([{messages:[{text:'previous computer'}],revision:2,stamp:'done',delay:20},
      {messages:[{text:'active computer'}],revision:3,stamp:'done'}]);
    scope.selected=null;
    scope.tasks=[{session_id:'s1',status:'completed',content_stamp:'done'}];
    scope.messageCache=scope.createMessageCache(null,3);
    let computer='one';
    scope.activeComputerScope=()=>`pc:${computer}:`;
    scope.currentComputerEpoch=()=>computer;
    scope.messageCache.save('s1',[],1,'old');
    const first=scope.prefetchSessionIntent('s1');
    assert.strictEqual(scope.prefetchSessionIntent('s1'),first,'repeated intent shares the request');
    computer='two';
    await scope.prefetchSessionIntent('s1');
    await first;
    assert.equal(calls.length,2,'computers with the same session ID get independent requests');
    assert.equal(scope.messageCache.peek('s1').messages[0].text,'active computer');
    assert.equal(scope.messageCache.peekFor('one','s1').stamp,'old','a result from an expired computer epoch is discarded');
  }
  {
    // Transient sync failure schedules automatic backoff retry (2s -> 4s) and clears the banner on recovery,
    // without waiting 60s for LIVE_POLL_MS.
    const {scope}=fixture([
      Error('HTTP 503'),
      Error('HTTP 503'),
      {messages:[{role:'user',text:'a'},{role:'assistant',text:'ok'}],revision:2,stamp:'9:completed'},
    ]);
    const retryTimers=[];
    scope.setTimeout=(fn,ms)=>{const h={fn,ms,cleared:false};retryTimers.push(h);return h};
    scope.clearTimeout=h=>{if(h)h.cleared=true};
    scope.serverMessages=[{role:'user',text:'a'}];scope.shownRevision=1;
    await scope.refreshMessages();
    assert.equal(scope.syncEl.textContent,'同步失败，正在重试…');
    assert.equal(scope.syncEl.hidden,false);
    const firstRetry=retryTimers.find(t=>!t.cleared&&t.ms===2000);
    assert.ok(firstRetry,'first retry must be scheduled at 2000ms');
    firstRetry.cleared=true;
    firstRetry.fn();
    await tick();
    await scope.messagesBusy;
    const secondRetry=retryTimers.find(t=>!t.cleared&&t.ms===4000);
    assert.ok(secondRetry,'second retry must back off to 4000ms');
    secondRetry.cleared=true;
    secondRetry.fn();
    await tick();
    await scope.messagesBusy;
    assert.equal(vm.runInContext('syncFailed',scope),false,'recovery clears syncFailed');
    assert.equal(scope.syncEl.hidden,true,'recovery hides the error banner');
    assert.equal(scope.serverMessages.length,2);
    assert.equal(retryTimers.filter(t=>!t.cleared).length,0,'no dangling retry timer remains after recovery');
  }
  {
    // Aborted request on messagesAbort must NOT falsely mark syncFailed=true.
    const {scope}=fixture(['hang']);
    scope.serverMessages=[{role:'user',text:'a'}];scope.shownRevision=1;
    const job=scope.refreshMessages();
    await tick();
    vm.runInContext('messagesAbort?.abort()',scope);
    await job;
    assert.equal(vm.runInContext('syncFailed',scope),false,'external abort must not trigger syncFailed');
    assert.equal(scope.syncEl.hidden,true);
  }
  {
    // Post-fetch render exception must NOT falsely flip syncFailed=true or loop retries.
    const {scope}=fixture([{messages:[{role:'user',text:'a'},{role:'assistant',text:'b'}],revision:2,stamp:'9:completed'}]);
    scope.console={error(){}};
    scope.renderConversation=()=>{throw Error('dom glitch')};
    await scope.refreshMessages();
    assert.equal(vm.runInContext('syncFailed',scope),false,'post-fetch render error must not show network syncFailed');
    assert.equal(scope.syncEl.hidden,true);
    assert.equal(scope.serverMessages.length,2);
  }

  {
    const {scope,calls,saved}=fixture([{messages:[{text:'latest'}],start:960,window_start:960,total:961,
      has_more:true,window_reset:true,revision:10,stamp:'9:completed'}]);
    Object.assign(scope,{serverWindowStart:0,serverTotalMessages:0,hasOlderMessages:false});
    scope.serverMessages=[{text:'ancient'}];scope.shownRevision=1;
    await scope.refreshMessages();
    assert.equal(calls.length,1,'ancient cache jumps to latest tail in one RTT');
    assert.equal(scope.serverWindowStart,960);
    assert.equal(scope.serverTotalMessages,961);
    assert.equal(scope.hasOlderMessages,true);
    assert.equal(scope.serverMessages[0].text,'latest');
    assert.equal(scope.renderOptions.at(-1).windowReset,true);
    assert.equal(saved.at(-1)[4].windowStart,960);
  }
  {
    const {scope,calls}=fixture([{start:980,window_start:980,total:981,messages:[{text:'fresh'}],
      window_reset:true,revision:2,stamp:'9:completed'}]);
    Object.assign(scope,{serverWindowStart:900,serverTotalMessages:902,hasOlderMessages:true});
    scope.serverMessages=[{text:'old'},{text:'changed'}];scope.shownRevision=1;
    // Force a local window-signature mismatch and check that recovery is a bounded tail.
    const first=scope.fetchBoardJson;
    let mismatch=true;
    scope.fetchBoardJson=(...args)=>mismatch?(mismatch=false,Promise.resolve({start:901,window_start:900,
      total:902,messages:[],window_sig:'invalid'})):first(...args);
    await scope.refreshMessages();
    assert.deepEqual(calls,['/api/sessions/s1/messages?tail=40&pv=3']);
    assert.equal(scope.serverMessages[0].text,'fresh');
  }
  {
    const {scope,calls}=fixture([{messages:[{text:'verified'}],revision:3,stamp:'9:completed'}]);
    scope.serverMessages=[{text:'unverified'}];scope.shownRevision=3;
    scope.tasksHydratedFromCache=true;
    vm.runInContext('shownStamp="9:completed"',scope);
    await scope.refreshMessages();
    assert.equal(calls.length,1,'unverified cold list must never suppress the initial read');
    assert.equal(scope.serverMessages[0].text,'verified');
  }
  {
    const {scope,calls}=fixture([Object.assign(Error('HTTP 400'),{status:400}),
      {start:60,total:100,messages:[{text:'legacy'}],revision:1,stamp:'9:completed'}]);
    scope.serverWindowStart=0;
    await scope.refreshMessages();
    assert.deepEqual(calls,['/api/sessions/s1/messages?tail=40&pv=3','/api/sessions/s1/messages?tail=40&pv=2']);
    assert.equal(scope.serverWindowStart,60);
    assert.equal(scope.serverMessages[0].text,'legacy');
    scope.activeConversationCacheScope=()=> 'pc:other:';
    assert.ok(scope.conversationMessagesPath('s1',0).endsWith('pv=3'),'fallback is isolated by computer');
  }
  {
    const current=[{text:'anchor'},{text:'latest'}];
    const {scope,calls}=fixture([]);
    Object.assign(scope,{serverWindowStart:40,serverTotalMessages:42,hasOlderMessages:true,
      loadingOlderMessages:false,olderMessagesError:''});
    scope.serverMessages=current;scope.shownRevision=1;
    let resolvePage;
    scope.fetchBoardJson=path=>{
      calls.push(path);
      return new Promise(resolve=>resolvePage=resolve)
    };
    const job=scope.loadOlderMessages();
    assert.equal(scope.loadOlderMessages(),job,'history requests are mutually exclusive');
    await tick();
    resolvePage({page:true,start:0,end:40,total:42,has_more:false,messages:Array.from({length:40},(_,i)=>({text:String(i)})),
      next_anchor_sig:scope.prefixSigV2(current)});
    await job;
    assert.deepEqual(calls,['/api/sessions/s1/messages?before=40&limit=40&pv=3']);
    assert.equal(scope.serverMessages.length,42);
    assert.equal(scope.serverWindowStart,0);
    assert.equal(scope.loadingOlderMessages,false);
    assert.equal(scope.renderOptions.at(-1).prependOlder,true);
  }

  {
    const {scope,calls}=fixture([{unchanged:true,start:502,window_start:500,total:502,messages:[],revision:7,stamp:'done'}]);
    scope.serverWindowStart=0;
    scope.tasks=[{session_id:'s1',status:'running',content_stamp:'done'}];
    scope.pendingCacheLoad={id:'s1',generation:1,promise:Promise.resolve().then(()=>{
      scope.serverWindowStart=500;scope.serverMessages=[{text:'cached1'},{text:'cached2'}];scope.shownRevision=7;
      vm.runInContext('shownStamp="done"',scope);
    })};
    await scope.refreshMessages();
    assert.ok(calls[0].includes('since=502&ws=500'),'hydration updates the absolute request window');
    assert.equal(scope.serverMessages.length,2);
  }
  {
    const {scope,calls}=fixture([{start:100,window_start:100,total:101,messages:[{text:'prefetched tail'}],
      window_reset:true,revision:2,stamp:'done'}]);
    scope.selected=null;scope.tasks=[{session_id:'s1',status:'completed',content_stamp:'done'}];
    scope.messageCache=scope.createMessageCache(null,80);
    scope.messageCache.save('s1',Array.from({length:100},()=>({text:'old'})),1,'old');
    await scope.prefetchSession(scope.tasks[0]);
    assert.deepEqual(calls,['/api/sessions/s1/messages?since=100&ws=0&max_delta=80&tail_fallback=40&rev=1&stamp=old&pv=3'],'hot background cache uses bounded delta, not a cold tail');
    assert.equal(scope.messageCache.peek('s1').windowStart,100);
    assert.equal(scope.messageCache.peek('s1').total,101);
  }
  {
    const {scope,calls}=fixture([]);
    Object.assign(scope,{serverWindowStart:80,serverTotalMessages:81,hasOlderMessages:true,
      loadingOlderMessages:false,olderMessagesError:''});
    scope.serverMessages=[{text:'latest'}];scope.shownRevision=1;
    scope.fetchBoardJson=async path=>{
      calls.push(path);
      const end=scope.serverWindowStart,start=Math.max(0,end-40);
      return {page:true,start,end,total:81,has_more:start>0,
        messages:Array.from({length:end-start},(_,i)=>({text:String(start+i)})),
        next_anchor_sig:scope.prefixSigV2(scope.serverMessages.slice(0,3))}
    };
    await scope.loadOlderMessages({all:true});
    assert.equal(calls.length,2);
    assert.equal(scope.serverMessages.length,81);
    assert.equal(scope.hasOlderMessages,false);
    // A mismatched page triggers exactly one bounded recovery read.
    scope.serverWindowStart=40;scope.hasOlderMessages=true;calls.length=0;
    scope.fetchBoardJson=async path=>{
      calls.push(path);
      return path.includes('before=')?{page:true,start:0,end:40,total:81,messages:Array(40).fill({text:'old'}),next_anchor_sig:'bad'}
        :{window_reset:true,start:80,window_start:80,total:81,messages:[{text:'recovered'}],revision:2,stamp:'9:completed'};
    };
    await scope.loadOlderMessages();
    assert.deepEqual(calls,['/api/sessions/s1/messages?before=40&limit=40&pv=3','/api/sessions/s1/messages?tail=40&pv=3']);
    assert.equal(scope.serverMessages[0].text,'recovered');
  }
  {
    const {scope}=fixture([]);
    Object.assign(scope,{serverWindowStart:40,loadingOlderMessages:false,olderMessagesError:''});
    scope.serverMessages=[{text:'one'}];
    let resolve;
    scope.fetchBoardJson=()=>new Promise(r=>resolve=r);
    const job=scope.loadOlderMessages();await tick();
    scope.selectionGeneration++;
    resolve({page:true,start:0,end:40,messages:Array(40).fill({text:'old'}),next_anchor_sig:scope.prefixSigV2(scope.serverMessages)});
    await job;
    assert.equal(scope.serverMessages.length,1,'late older pages cannot modify a new selection');
    assert.equal(scope.loadingOlderMessages,false);
  }
  // An upgraded content stamp must bypass the completed-session cache; mapped
  // signatures then force one bounded full read and persist the healed history.
  for(const windowed of [false,true]){
    const {scope,calls}=fixture([]);
    const cached=[{role:'assistant',text:'![图](shots/shot.png)'}];
    const mapped=[{...cached[0],inline_images:[{source:'shots/shot.png',url:'/api/sessions/s1/images/0/0'}]}];
    const start=windowed?100:0;
    scope.selected=null;scope.tasks=[{session_id:'s1',status:'completed',content_stamp:'images-v2'}];
    scope.messageCache=scope.createMessageCache(null,80);
    scope.messageCache.save('s1',cached,1,'old',{windowStart:start,total:start+1});
    const responses=[
      {start:start+1,...(windowed?{window_start:start,window_sig:scope.prefixSigV2(mapped)}:{prefix_sig_v2:scope.prefixSigV2(mapped)}),
        total:start+2,messages:[{text:'latest'}],revision:2,stamp:'images-v2'},
      {window_reset:true,start,window_start:start,total:start+2,messages:[...mapped,{text:'latest'}],revision:2,stamp:'images-v2'},
    ];
    scope.fetchBoardJson=async path=>{calls.push(path);return responses.shift()};
    await scope.prefetchSession(scope.tasks[0]);
    assert.equal(calls.length,2,'upgraded completed cache automatically performs one full recovery read');
    assert.equal(calls[1],'/api/sessions/s1/messages?tail=40&pv=3');
    assert.deepEqual(scope.messageCache.peek('s1').messages,[...mapped,{text:'latest'}]);
    assert.equal(scope.messageCache.peek('s1').stamp,'images-v2');
  }
  {
    const {scope,calls}=fixture([{start:502,window_start:500,total:503,has_more:true,
      messages:[{text:'new'}],window_sig:'',revision:2,stamp:'done'}]);
    scope.selected=null;scope.tasks=[{session_id:'s1',status:'completed',content_stamp:'done'}];
    scope.messageCache=scope.createMessageCache(null,80);
    scope.messageCache.save('s1',[{text:'a'},{text:'b'}],1,'old',{windowStart:500,total:502});
    scope.fetchBoardJson=async path=>{
      calls.push(path);
      return {start:502,window_start:500,total:503,has_more:true,messages:[{text:'new'}],
        window_sig:scope.prefixSigV2([{text:'a'},{text:'b'}]),revision:2,stamp:'done'};
    };
    const data=await scope.prefetchSession(scope.tasks[0]);
    assert.deepEqual(calls,['/api/sessions/s1/messages?since=502&ws=500&max_delta=80&tail_fallback=40&rev=1&stamp=old&pv=3']);
    assert.equal(data.window_start,500);assert.equal(data.has_more,true);
    assert.deepEqual(Array.from(data.messages,m=>m.text),['a','b','new']);
  }
  {
    const {scope,calls}=fixture([]);
    scope.selected=null;scope.messageCache=scope.createMessageCache(null,80);
    scope.messageCache.save('s1',[{text:'a'}],1,'old',{windowStart:500,total:501});
    scope.fetchBoardJson=async path=>{calls.push(path);return {start:501,window_start:500,
      messages:[],window_sig:'drift',revision:2,stamp:'done'}};
    assert.equal(await scope.prefetchSession({session_id:'s1',content_stamp:'done'},{incrementalOnly:true}),null);
    assert.deepEqual(calls,['/api/sessions/s1/messages?since=501&ws=500&max_delta=80&rev=1&stamp=old&pv=3']);
  }
  {
    for(const ws of [0,500]){
      const {scope,calls}=fixture([]);scope.isShareGuest=()=>true;
      const data=await scope.fetchConversationMessages('s1',0,1,'old',{windowStart:ws},async path=>{
        calls.push(path);
        if(path.includes('?'))throw Object.assign(Error('HTTP 400'),{status:400});
        return {messages:[{text:'legacy guest'}]};
      });
      assert.equal(data.messages[0].text,'legacy guest');
      assert.deepEqual(calls,['/api/sessions/s1/messages?tail=40&pv=3','/api/sessions/s1/messages']);
      assert.equal(scope.conversationMessagesPath('s1',2,1,'old',{windowStart:0}),
        '/api/sessions/s1/messages?since=2&rev=1&stamp=old&pv=2');
      assert.equal(scope.conversationMessagesPath('s1',2,1,'old',{windowStart:500}),'/api/sessions/s1/messages');
    }
  }
  {
    const {scope,calls}=fixture([]);
    const fetcher=async path=>{calls.push(path);if(path.includes('?'))throw Error('HTTP 400');return {messages:[]}};
    await scope.fetchConversationMessages('s1',0,undefined,undefined,{},fetcher);
    assert.deepEqual(calls,['/api/sessions/s1/messages?tail=40&pv=3','/api/sessions/s1/messages?tail=40&pv=2','/api/sessions/s1/messages']);
    calls.length=0;await scope.fetchConversationMessages('s1',0,undefined,undefined,{},fetcher);
    assert.deepEqual(calls,['/api/sessions/s1/messages'],'unsupported tail is remembered');
    calls.length=0;
    await assert.rejects(scope.fetchConversationMessages('s1',0,undefined,undefined,{},async path=>{
      calls.push(path);throw Error('HTTP 400');
    }));
    assert.equal(calls.length,1,'a bare legacy 400 is never retried in a loop');
  }
  {
    const {scope,calls}=fixture([]);
    Object.assign(scope,{serverWindowStart:40,loadingOlderMessages:false,olderMessagesError:''});
    scope.serverMessages=[{text:'old'}];scope.shownRevision=1;
    let buttonUpdates=0;scope.messageNodes=new Map([['older-messages-bar',{}]]);
    scope.syncOlderConversationButton=()=>buttonUpdates++;
    scope.fetchBoardJson=async path=>{
      calls.push(path);
      return path.includes('before=')?{page:true,start:0,end:40,messages:[],next_anchor_sig:'bad'}:
        {window_reset:true,start:80,window_start:80,total:81,has_more:true,messages:[{text:'recovered'}],revision:2,stamp:'9:completed'};
    };
    await scope.loadOlderMessages();
    assert.equal(scope.olderMessagesError,'','successful boundary recovery clears the old error');
    assert.equal(scope.renders,1,'self healing renders only the latest window');
    assert.equal(buttonUpdates,1,'loading completion updates the button without a transcript repaint');
    scope.fetchBoardJson=async()=>{throw Error('offline')};
    await scope.loadOlderMessages();
    assert.equal(scope.olderMessagesError,'暂时无法加载更早消息，请重试');
    assert.equal(buttonUpdates,2);assert.equal(scope.renders,1);
  }
  {
    const {scope,calls}=fixture([]);
    scope.selected=null;scope.messageCache=scope.createMessageCache(null,80);
    scope.messageCache.save('s1',[{text:'cached'}],1,'old');
    scope.fetchBoardJson=async path=>{
      calls.push(path);
      if(path.endsWith('pv=3'))throw Object.assign(Error('HTTP 400'),{status:400});
      return {messages:[{text:'legacy updated'}],revision:2,stamp:'done'};
    };
    const data=await scope.prefetchSession({session_id:'s1',content_stamp:'done'});
    assert.equal(data.messages[0].text,'legacy updated','prefetch must propagate 400 into protocol fallback');
    assert.equal(calls.length,2);assert.ok(calls[1].endsWith('&pv=2'));
    scope.fetchBoardJson=()=>new Promise(()=>{});
    const pending=scope.prefetchSession({session_id:'s2',content_stamp:'done'},{intent:true});
    await tick();scope.cancelOtherMessagePrefetches('s1');
    assert.equal(await pending,null,'abort settles even if the underlying transport ignores its signal');
  }
  console.log('conversation sync ok');
})().catch(e=>{console.error(e);process.exit(1)});
