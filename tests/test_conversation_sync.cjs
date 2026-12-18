// The open conversation keeps up with the board: no stale-cache lockout, no out-of-order replies,
// no hung request, an immediate refresh on return, a visible sync state, pushed changes.
const assert=require('node:assert/strict'),vm=require('node:vm');
const {getEventListeners}=require('node:events');
const {legacy}=require('./harness/frontend.cjs');
const code=legacy('api.js','message-cache.js','sync.js','live-updates.js','live-updates-bindings.js');
const tick=()=>new Promise(r=>setTimeout(r,0));

function fixture(responses){
  const calls=[],saved=[],listeners={},docListeners={};
  const scope={setTimeout,clearTimeout,AbortController,Date,Promise,Error,Number,boardBase:'',
    selected:'s1',selectionGeneration:1,serverMessages:[],shownRevision:-1,draft:null,tasks:[{session_id:'s1',content_stamp:'9:completed'}],
    pendingRead:false,messages:{replaceChildren(){}},empty:()=>null,optimisticItems:()=>[],renderConversation(){scope.renders++},renders:0,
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
    assert.deepEqual(calls,['/api/sessions/s1/messages','/api/sessions/s1/messages?since=1&rev=3&stamp=1%3Arunning&pv=2']);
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
    assert.equal(pending(120),undefined,'the unchanged event does not request a refresh');
    source.onerror();fire(5000);
    assert.equal(vm.runInContext('liveEvents',scope),false,'a sustained error falls back to quick polling');
    assert.ok(pending(3000));
    source.onmessage({data:'1.3'});fire(120);
    assert.equal(scope.refreshCalls,2,'a changed version after reconnect refreshes once');
    assert.equal(pending(3000),undefined);
    docListeners.visibilitychange();listeners.focus();listeners.pageshow();await tick();
    assert.equal(scope.refreshCalls,3,'returning to the page refreshes once');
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
    assert.deepEqual(calls,['/api/sessions/s1/messages?since=2&rev=7&stamp=99%3Arunning&pv=2'],'first network call after IDB hydrate must request incremental delta with rev & stamp');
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
    assert.equal(scope.prefetchPriority(done,new Set(['s1'])),0);
    assert.equal(scope.prefetchPriority({...done,last_activity_at:Date.now()/1000-119}),0);
    for(const fields of [{status:'running'},{status:'launching'},{team:{status:'running'}},
      {pending_outbox:[{}]},{needs_approval:true},{pending_approvals:1},{awaiting:'question'},{needs_input:true},{pinned:true}]){
      assert.equal(scope.prefetchPriority({...done,...fields}),1,JSON.stringify(fields));
    }
    scope.messageCache.touch('s1',{opened:true});
    assert.equal(scope.prefetchPriority(done),1);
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
  console.log('conversation sync ok');
})().catch(e=>{console.error(e);process.exit(1)});
