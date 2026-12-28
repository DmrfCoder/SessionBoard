const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {legacy, page} = require('./harness/frontend.cjs');
const read = path => fs.readFileSync('web/src/'+path, 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

function element(tag='div') {
  const classes=new Set(),handlers=new Map();
  const node={tagName:tag.toUpperCase(),children:[],dataset:{},style:{},hidden:false,src:'',textContent:'',
    classList:{add(...xs){xs.forEach(x=>classes.add(x))},remove(...xs){xs.forEach(x=>classes.delete(x))},
      contains(x){return classes.has(x)},toggle(x,on){if(on)classes.add(x);else classes.delete(x)}},
    setAttribute(k,v){this[k]=String(v)},getAttribute(k){return this[k]||null},removeAttribute(k){delete this[k]},
    append(...xs){for(const x of xs){if(x){x.parent=this;this.children.push(x)}}},
    replaceChildren(...xs){this.children=[];this.append(...xs)},
    addEventListener(name,fn){const list=handlers.get(name)||[];list.push(fn);handlers.set(name,list)},
    removeEventListener(){}, dispatch(name,event={}){for(const fn of handlers.get(name)||[])fn({target:this,preventDefault(){},stopPropagation(){},...event})},
    querySelector(sel){return this.querySelectorAll(sel)[0]||null},
    querySelectorAll(sel){const all=[];for(const child of this.children){
      if(sel==='img'&&child.tagName==='IMG'||sel==='progress'&&child.tagName==='PROGRESS'||sel.startsWith('.')&&child.className?.split(' ').includes(sel.slice(1)))all.push(child);
      all.push(...(child.querySelectorAll?.(sel)||[]))}return all},
    focus(){},pause(){this.pauses=(this.pauses||0)+1},load(){this.loads=(this.loads||0)+1},play(){this.plays=(this.plays||0)+1;return Promise.resolve()},
  };
  Object.defineProperty(node,'className',{get(){return [...classes].join(' ')},set(v){classes.clear();String(v).split(' ').filter(Boolean).forEach(x=>classes.add(x))}});
  return node;
}
function photoContext(extra={}) {
  const ids=new Map(),revoked=[],images=[],videos=[];
  const $=id=>{if(!ids.has(id))ids.set(id,element());return ids.get(id)};
  const context={$,document:{createElement:element},Blob,AbortController,URL:{createObjectURL:()=>`blob:local-${Math.random()}`,revokeObjectURL:u=>revoked.push(u)},
    setTimeout,clearTimeout,selected:null,draft:null,pendingPhotos:[],
    Tatai:{net:{upload:async()=>({ok:true,text:async()=>'{"image_id":"x.mp4","url":"/api/sessions/s/uploads/x.mp4","kind":"video"}'}),
      seedVideo:(p,b)=>{videos.push([p,b]);return 'blob:seed'},seedImage:(p,b)=>{images.push([p,b]);return 'blob:image'}}},
    ...extra};
  vm.createContext(context);vm.runInContext(legacy('api.js','photos.js','prompt-drafts.js'),context);
  return {context,$,revoked,images,videos,run:code=>vm.runInContext(code,context)};
}

test('mobile picker supports photo and video libraries, paste supports video, lightbox is inline/native',()=>{
  const html=read('index.html');
  assert.match(html,/id="photo-input"[^>]*accept="image\/\*,video\/\*"/);
  assert.match(html,/aria-label="从相册选择照片或视频" title="添加照片或视频"/);
  assert.match(html,/可以附照片或视频/);
  assert.match(html,/<video id="lightbox-video" controls playsinline preload="metadata">/);
  for(const id of ['lightbox-video-stage','lightbox-video-loading','lightbox-video-error'])assert.ok(html.includes(`id="${id}"`));
  assert.match(read('legacy/composer-bindings.js'),/startsWith\('video\/'\)/);
  assert.match(read('i18n/en-US.js'),/Uploading video/);
});

test('media MIME normalization handles iOS empty/octet types, codecs and all supported video extensions',()=>{
  const {context,run}=photoContext();
  for(const [name,type,out] of [['a.MOV','','video/quicktime'],['a.mp4','application/octet-stream','video/mp4'],
    ['a.webm','video/webm; codecs=vp9','video/webm'],['a.m4v','','video/x-m4v'],['a.heic','','image/heic'],['a.heif','','image/heif']]){
    context.file={name,type};assert.equal(run('normalizedMediaType(file)'),out)
  }
});

test('image 8 MiB / video 64 MiB validation and clear unsupported-format messages',()=>{
  const {context,$,run}=photoContext();run('extractPendingVideoPreview=()=>Promise.resolve()');
  for(const file of [{name:'a.jpg',type:'image/jpeg',size:8*1024*1024+1},{name:'a.mp4',type:'video/mp4',size:64*1024*1024+1},{name:'a.txt',type:'text/plain',size:10}]){
    context.files=[file];run('addPhotos(files)');assert.equal(context.pendingPhotos.length,0);
    assert.match($('photo-error').textContent,file.name.endsWith('jpg')?/8 MB/:file.name.endsWith('mp4')?/64 MB/:/MP4、MOV、WebM、M4V/)
  }
  context.files=[{name:'a.mp4',type:'',size:64*1024*1024}];run('addPhotos(files)');assert.equal(context.pendingPhotos[0].kind,'video');
  assert.ok($('pending-photos').children[0].classList.contains('is-video'));
  assert.equal($('pending-photos').children[0].querySelector('img').src,'');
});

test('video drafts and oversized files stay in memory and never call arrayBuffer or IDB put',async()=>{
  const {context,run}=photoContext();let reads=0,puts=0;
  context.idb={put:async()=>puts++,remove:async()=>{},get:async()=>[]};
  context.items=[{kind:'video',file:{name:'a.mp4',size:20,type:'video/mp4',arrayBuffer(){reads++;throw Error('forbidden')}}},
    {file:{name:'a.jpg',size:9*1024*1024,type:'image/jpeg',arrayBuffer(){reads++;throw Error('forbidden')}}}];
  run('store=createPhotoDraftStore(idb)');await run("store.persist('s',items)");
  assert.equal(reads,0);assert.equal(puts,0);assert.equal(run("store.restore('s').length"),2);
  context.items=[{file:{name:'a.jpg',size:1,type:'image/jpeg',arrayBuffer:async()=>new Uint8Array([1]).buffer},type:'image/jpeg'}];
  await run("store.persist('s',items)");assert.equal(puts,1);
});

test('pre-upload videos are serialized, skipped compression, progress rendered and originals seeded only in video cache',async()=>{
  let active=0,max=0,resolveFirst;const waiting=[];
  const {context,$,run,videos,images}=photoContext({selected:'s'});
  context.Tatai.net.upload=(path,body,type,opts)=>{active++;max=Math.max(max,active);opts.onProgress({loaded:body.size/2,total:body.size});
    return new Promise(resolve=>waiting.push(()=>{active--;resolve({ok:true,text:async()=>JSON.stringify({image_id:body.name,url:path+'/'+body.name,poster_url:path+'/x.poster.jpg',kind:'video'})})}))};
  run('compressImageForUpload=()=>{throw Error("video compression forbidden")};extractPendingVideoPreview=()=>Promise.resolve()');
  context.files=[{name:'a.mp4',type:'video/mp4',size:20},{name:'b.mov',type:'video/quicktime',size:20}];
  run('addPhotos(files)');await tick();assert.equal(active,1);assert.equal(context.pendingPhotos[0].uploadPercent,50);
  const tile=$('pending-photos').children[0];assert.equal(tile.querySelector('progress').value,50);assert.equal(tile.querySelector('.pending-photo-progress-label').textContent,'50%');
  waiting.shift()();await tick();assert.equal(active,1);waiting.shift()();await Promise.all(context.pendingPhotos.map(p=>p.preUpload.promise));
  assert.equal(max,1);assert.equal(videos.length,2);assert.equal(images.length,0);
  assert.equal(context.pendingPhotos[0].preUpload.imageId,'a.mp4');
});

test('send-time upload forwards progress and serializes video; image+video order survives existing image_ids',async()=>{
  const {context,run}=photoContext();let active=0,max=0;
  context.photos=[{kind:'video',file:{size:20},type:'video/mp4'},{kind:'video',file:{size:20},type:'video/mp4'}];context.ids=['existing'];
  context.upload=async(photo,opts)=>{active++;max=Math.max(max,active);opts.onProgress({loaded:10,total:20});await tick();active--;
    return {ok:true,text:async()=>JSON.stringify({image_id:'v'+context.photos.indexOf(photo)})}};
  context.ids=[];await run('uploadPhotosConcurrently(photos,ids,upload)');assert.equal(max,1);assert.deepEqual([...context.ids],['v0','v1']);assert.equal(context.photos[1].uploadPercent,50);
});

for(const status of [502,503,504])test(`pre-upload ${status} falls back to a fresh upload on send`,async()=>{
  const {context,run}=photoContext({selected:'s'});let preCalls=0,sendCalls=0;
  context.Tatai.net.upload=async()=>{preCalls++;return {ok:false,status,text:async()=>'{}'}};
  context.photo={kind:'video',type:'video/mp4',file:{name:'v.mp4',size:20},url:'blob:v'};
  await run('startPhotoPreUpload(photo)');
  assert.equal(context.photo.preUpload.status,status);assert.ok(context.photo.preUpload.error);
  context.upload=async()=>{sendCalls++;return {ok:true,status:201,text:async()=>' {"image_id":"v.mp4"} '}};
  context.ids=[];
  await run('uploadPhotosConcurrently([photo],ids,upload,4,{targetKey:"session:s",compId:"",sessionId:"s"})');
  assert.equal(preCalls,1);assert.equal(sendCalls,1);assert.deepEqual([...context.ids],['v.mp4']);
  assert.equal(context.photo.preUpload.error,'');assert.equal(context.photo.preUpload.status,0);
});

for(const status of [413,415])test(`pre-upload ${status} rejects send once, then retry uploads successfully`,async()=>{
  const {context,run}=photoContext({selected:'s'});let sendCalls=0;
  context.Tatai.net.upload=async()=>({ok:false,status,text:async()=>'{}'});
  context.photo={kind:'video',type:'video/mp4',file:{name:'v.mp4',size:20},url:'blob:v'};
  await run('startPhotoPreUpload(photo)');
  assert.equal(context.photo.preUpload.status,status);
  context.upload=async()=>{sendCalls++;return {ok:true,status:201,text:async()=>' {"image_id":"v.mp4"} '}};
  context.ids=[];
  const send=()=>run('uploadPhotosConcurrently([photo],ids,upload,4,{targetKey:"session:s",compId:"",sessionId:"s"})');
  await assert.rejects(send(),new RegExp(`（${status}）`));
  assert.equal(sendCalls,0);assert.equal(context.ids.length,0);
  assert.equal(context.photo.preUpload.error,'');assert.equal(context.photo.preUpload.status,0);
  await send();assert.equal(sendCalls,1);assert.deepEqual([...context.ids],['v.mp4']);
});

test('older pre-upload refusal without status is consumed once; other target errors remain isolated',async()=>{
  const {context,run}=photoContext();let calls=0;
  context.photo={kind:'video',file:{size:20},preUpload:{targetKey:'session:s',compId:'',error:'请升级（413）'}};
  context.upload=async()=>{calls++;return {ok:true,text:async()=>' {"image_id":"v.mp4"} '}};
  context.ids=[];
  await assert.rejects(run('uploadPhotosConcurrently([photo],ids,upload,4,{targetKey:"session:s",compId:""})'),/413/);
  assert.equal(calls,0);
  await run('uploadPhotosConcurrently([photo],ids,upload,4,{targetKey:"session:s",compId:""})');
  assert.equal(calls,1);
  context.photo.preUpload.error='other computer';context.photo.preUpload.status=413;context.ids=[];
  await run('uploadPhotosConcurrently([photo],ids,upload,4,{targetKey:"session:s",compId:"other"})');
  assert.equal(calls,2);assert.equal(context.photo.preUpload.error,'other computer');assert.equal(context.photo.preUpload.status,413);
});

test('plain-text gateway 413 keeps status and refuses only the first send',async()=>{
  const {context,run}=photoContext({selected:'s'});let calls=0;
  context.Tatai.net.upload=async()=>({ok:false,status:413,text:async()=>'Request Entity Too Large'});
  context.photo={kind:'video',type:'video/mp4',file:{name:'v.mp4',size:20},url:'blob:v'};
  await run('startPhotoPreUpload(photo)');assert.equal(context.photo.preUpload.status,413);
  context.upload=async()=>{calls++;return {ok:true,text:async()=>' {"image_id":"v.mp4"} '}};context.ids=[];
  const send=()=>run('uploadPhotosConcurrently([photo],ids,upload,4,{targetKey:"session:s",compId:""})');
  await assert.rejects(send(),/413/);assert.equal(calls,0);
  await send();assert.equal(calls,1);assert.equal(context.photo.preUpload.status,0);
});

test('session pre-upload poster fills pending and optimistic cards without downloading original video',async()=>{
  const {context,$,run,revoked}=photoContext({selected:'s'});const loads=[];
  context.Tatai.net.upload=async()=>({ok:true,status:201,text:async()=>JSON.stringify({image_id:'v.mp4',poster_url:'/api/sessions/s/uploads/v.poster.jpg'})});
  context.Tatai.net.image=(path,apply)=>{loads.push(path);apply('blob:server-poster');return Promise.resolve('blob:server-poster')};
  context.Tatai.net.loadVideo=()=>{throw Error('video prefetch forbidden')};
  vm.runInContext(legacy('outbox.js','messages.js'),context);
  context.photo={kind:'video',type:'video/mp4',file:{name:'v.mp4',size:12799},url:'blob:v'};
  context.pendingPhotos=[context.photo];
  await run('startPhotoPreUpload(photo)');
  assert.equal(context.photo.posterUrl,undefined);assert.equal(context.photo.serverPosterUrl,'/api/sessions/s/uploads/v.poster.jpg');
  assert.equal($('pending-photos').querySelector('img').src,'blob:server-poster');
  assert.equal($('pending-photos').querySelector('img').hidden,false);
  const optimistic=run('optimisticNode({photos:[photo]})');
  assert.equal(optimistic.querySelector('img').src,'blob:server-poster');
  assert.match(optimistic.querySelector('.attachment-video-badges').textContent,/13 KB/);
  assert.ok(loads.length>=2);assert.ok(loads.every(path=>path.endsWith('.poster.jpg')));
  // A later local frame cannot replace the authoritative server poster.
  context.photo.posterUrl='blob:local-poster';run('renderPendingPhotos()');
  assert.equal($('pending-photos').querySelector('img').src,'blob:server-poster');
  context.Tatai.net.image=(path,apply)=>{apply(path);return Promise.resolve(path)};
  assert.equal(run('optimisticNode({photos:[photo]})').querySelector('img').src,'/api/sessions/s/uploads/v.poster.jpg');
  run('clearPendingPhotos()');assert.deepEqual(revoked,['blob:v','blob:local-poster']);
});

test('pre-upload retains authoritative session posters, never draft posters or local poster cache seeds',async()=>{
  for(const local of [false,true]){
    const {context,run,images}=photoContext(local?{selected:'s'}:{draft:{id:'d',root:'root'}});
    context.Tatai.net.upload=async path=>({ok:true,status:201,text:async()=>JSON.stringify({image_id:'v.mp4',poster_url:path+'/v.poster.jpg'})});
    context.photo={kind:'video',type:'video/mp4',file:{name:'v.mp4',size:20},url:'blob:v',...(local?{posterUrl:'blob:local-poster',posterBlob:new Blob(['local'],{type:'image/jpeg'})}:{})};
    await run('startPhotoPreUpload(photo)');assert.equal(context.photo.serverPosterUrl,local?'/api/sessions/s/uploads/v.poster.jpg':undefined);assert.deepEqual(images,[]);
    if(local)assert.equal(context.photo.posterUrl,'blob:local-poster');
  }
});

test('foreground upload never seeds a local poster into the server poster cache',async()=>{
  const {context,run,images}=photoContext();
  context.photo={kind:'video',type:'video/mp4',file:new Blob(['v'],{type:'video/mp4'}),posterBlob:new Blob(['local'],{type:'image/jpeg'})};
  context.ids=[];
  context.upload=async()=>({ok:true,text:async()=>JSON.stringify({image_id:'v.mp4',poster_url:'/api/sessions/s/uploads/v.poster.jpg'})});
  await run('uploadPhotosConcurrently([photo],ids,upload,4,{sessionId:"s"})');
  assert.deepEqual(images,[]);assert.equal(context.photo.serverPosterUrl,'/api/sessions/s/uploads/v.poster.jpg');
});

test('draft/session reconciliation seeds video memory cache, never image cache',()=>{
  const {context,run,videos,images}=photoContext();context.blob=new Blob(['x'],{type:'video/mp4'});
  run("rememberDraftPhotoBlobs('s','hello',[blob]); applyDraftPhotoBlobsForSession('s',[{role:'user',text:'hello',images:[{url:'/api/sessions/s/uploads/x.mp4',kind:'video'}]}])");
  run("seedMatchedServerMessageImages({requestId:'r',photos:[{file:blob}]},[{role:'user',request_id:'r',images:[{url:'/api/sessions/s/uploads/y.mp4'}]}])");
  assert.equal(videos.length,2);assert.equal(images.length,0);
});

test('video memory LRU enforces 3 entries / 128 MiB, revokes evictions and transport disposal, direct uses Range URL',async()=>{
  const {createVideoCache,createNet}=await import('../web/src/net/transport.js');
  const {createDirectTransport}=await import('../web/src/net/direct.js');
  const revoked=[];let i=0;const cache=createVideoCache({urlApi:{createObjectURL:()=>`blob:${++i}`,revokeObjectURL:u=>revoked.push(u)}});
  for(const key of ['a','b','c'])cache.seed(key,{size:50*1024*1024});assert.equal(cache.peek('a'),null);assert.equal(revoked.length,1);
  cache.peek('b');cache.seed('d',{size:1});cache.seed('e',{size:1});assert.equal(cache.peek('c'),null);cache.dispose();assert.equal(revoked.length,5);
  const a=createDirectTransport({base:'/tower',fetch:()=>{throw Error('must not prefetch')}}),b=createDirectTransport({fetch:()=>{}});
  const net=createNet(a);assert.equal(await net.loadVideo('/api/sessions/s/uploads/a.mp4'),'/tower/api/sessions/s/uploads/a.mp4');
  const seeded=net.seedVideo('/api/v',new Blob(['v']));assert.equal(await net.loadVideo('/api/v'),seeded);net.use(b);assert.equal(net.peekVideo('/api/v'),null);a.dispose();b.dispose();
});

test('direct upload optional XHR reports progress and returns Response-compatible JSON/headers',async()=>{
  const {createDirectTransport}=await import('../web/src/net/direct.js');const old=global.XMLHttpRequest;let xhr;
  global.XMLHttpRequest=class {constructor(){xhr=this;this.upload={};this.status=201;this.responseText='{"image_id":"v"}'}
    open(method,path){this.method=method;this.path=path}setRequestHeader(){}getAllResponseHeaders(){return 'Content-Type: application/json\r\n'}send(body){this.upload.onprogress({loaded:2,total:4,lengthComputable:true});this.onload()}};
  try{const progress=[];const t=createDirectTransport({base:'/tower',fetch:()=>{throw Error('XHR expected')}});
    const res=await t.upload('/api/uploads',new Blob(['test']),'video/mp4',{onProgress:p=>progress.push(p)});
    assert.equal(res.ok,true);assert.equal(res.status,201);assert.equal(res.headers.get('content-type'),'application/json');assert.deepEqual(await res.json(),{image_id:'v'});
    assert.deepEqual(progress,[{loaded:2,total:4}]);assert.equal(xhr.path,'/tower/api/uploads');t.dispose();
  }finally{global.XMLHttpRequest=old}
});

test('relay video only downloads on loadVideo, reports drain progress, memory hit avoids second request and abort prevents seed',async()=>{
  const {createRelayTransport}=await import('../web/src/net/relay.js');let calls=0;
  const client={version:2,request:async opts=>{calls++;assert.equal(opts.headers.find(([k])=>k==='accept')[1],'video/*');
    return {status:200,headers:[['content-length','4'],['content-type','video/mp4']],body:{async *[Symbol.asyncIterator](){yield new Uint8Array([1,2]);yield new Uint8Array([3,4])}}}}};
  const connection={client,status:{state:'connected',maxStreams:4},whenConnected:async()=>client};
  const t=createRelayTransport({connection,images:{dispose(){}}});assert.equal(calls,0);
  const progress=[];const url=await t.loadVideo('/api/video',{onProgress:p=>progress.push(p)});assert.match(url,/^blob:/);assert.deepEqual(progress,[{loaded:2,total:4},{loaded:4,total:4}]);
  assert.equal(await t.loadVideo('/api/video'),url);assert.equal(calls,1);
  const controller=new AbortController();controller.abort();await assert.rejects(t.loadVideo('/api/new',{signal:controller.signal}),{name:'AbortError'});t.dispose();
});

test('poster persistence whitelist excludes original video and ImageCache refuses video seeding',async()=>{
  const {isPersistableImagePath,ImageCache}=await import('../web/src/net/images.js');
  const path='/api/sessions/12345678-1234-1234-1234-123456789abc/uploads/abcdefghijklmnopqrstuvwx';
  assert.ok(isPersistableImagePath(path+'.poster.jpg'));
  for(const ext of ['mp4','mov','webm','m4v'])assert.equal(isPersistableImagePath(path+'.'+ext),false);
  const cache=new ImageCache({fetchImage:()=>{throw Error('forbidden')},document:null,store:null});
  assert.equal(cache.seed(path+'.mp4',new Blob(['v'],{type:'video/mp4'})),null);cache.dispose();
});

function lightboxContext(extra={}) {
  const ids=new Map();const $=id=>{if(!ids.has(id))ids.set(id,element());return ids.get(id)};
  const document={activeElement:null,createElement:element,addEventListener(){}};
  const context={$,document,Tatai:{net:{loadVideo:async()=> 'blob:video'}},AbortController,setTimeout,clearTimeout,
    draft:null,history:{state:null,pushState(){},length:1},location:{pathname:'/',search:''},window:{innerWidth:600,innerHeight:800},...extra};
  vm.createContext(context);vm.runInContext(legacy('overlays.js'),context);
  return {context,$,run:code=>vm.runInContext(code,context)};
}

test('lightbox mixed gallery downloads on explicit video selection, pause+abort+clear on switch/close, ignores stale completion',async()=>{
  const {context,$,run}=lightboxContext();const calls=[];let finish;
  context.Tatai.net.loadVideo=(path,opts)=>{calls.push({path,opts});return new Promise(resolve=>finish=resolve)};
  context.gallery=[{src:'/api/a.jpg',alt:'photo'},{src:'/api/a.mp4',kind:'video',alt:'video'}];
  run('openLightbox(gallery[0].src,"photo",gallery)');assert.equal(calls.length,0);
  run('stepLightbox(1)');assert.equal(calls.length,1);assert.ok($('lightbox').classList.contains('is-video'));assert.equal($('lightbox-image').hidden,true);
  calls[0].opts.onProgress({loaded:20,total:40});assert.match($('lightbox-video-loading').textContent,/50%/);
  run('stepLightbox(-1)');assert.equal(calls[0].opts.signal.aborted,true);assert.ok($('lightbox-video').pauses>0);assert.equal($('lightbox-video').src,undefined);
  finish('blob:stale');await tick();assert.notEqual($('lightbox-video').src,'blob:stale');
  run('stepLightbox(1)');finish('blob:ok');await tick();assert.equal($('lightbox-video').src,'blob:ok');assert.ok($('lightbox-video').plays>0);
  run('closeLightbox()');assert.ok(calls[1].opts.signal.aborted);assert.equal($('lightbox-video').src,undefined);assert.equal($('lightbox-video-stage').hidden,true);
});

test('video card uses poster only, dark placeholder without poster, supports duration+size badges and no media fetch',()=>{
  const {context,run}=lightboxContext();const fetched=[];context.Tatai.net.image=(path,apply)=>{fetched.push(path);apply('blob:poster');return Promise.resolve('blob:poster')};
  vm.runInContext(legacy('messages.js'),context);context.media={url:'/api/a.mp4',kind:'video',alt:'clip',poster_url:'/api/a.poster.jpg',duration:60,size:1024*1024};
  const node=run('videoAttachmentNode(media)');assert.ok(node.classList.contains('attachment-video'));assert.deepEqual(fetched,['/api/a.poster.jpg']);assert.equal(node.dataset.mediaSrc,'/api/a.mp4');
  assert.match(node.querySelector('.attachment-video-badges').textContent,/1.0 MB/);
  context.media={url:'/api/no.mov',alt:'clip'};assert.equal(run('isVideoAttachment(media)'),true);const blank=run('videoAttachmentNode(media)');assert.equal(blank.querySelector('img'),null);
});

test('video size badges use bytes, rounded-up KB and decimal MB at unit boundaries',()=>{
  const {context,run}=lightboxContext();vm.runInContext(legacy('messages.js'),context);
  for(const [size,label] of [[1,'1 B'],[1023,'1023 B'],[1024,'1 KB'],[12799,'13 KB'],[1024*1024-1,'1024 KB'],[1024*1024,'1.0 MB'],[1.5*1024*1024,'1.5 MB']]){
    context.media={url:'/api/v.mp4',kind:'video',size};
    const badge=run('videoAttachmentNode(media)').querySelector('.attachment-video-badges');
    assert.equal(badge.textContent,label);assert.doesNotMatch(badge.textContent,/0\.0 MB/);
  }
  context.media={url:'/api/v.mp4',kind:'video',size:0};
  assert.equal(run('videoAttachmentNode(media)').querySelector('.attachment-video-badges').textContent,'视频');
});

test('video errors are actionable, gestures ignore video stage and source obeys strict shell safety',()=>{
  const {run}=photoContext();assert.match(run('uploadProblem(413,{})'),/升级电脑端/);assert.match(run('uploadProblem(415,{})'),/MP4/);
  assert.match(run("uploadProblem(400,{error:'MESSAGE_TOO_LARGE'})"),/升级/);
  const bindings=read('legacy/overlay-bindings.js');assert.match(bindings,/#lightbox-video-stage/);assert.match(bindings,/contains\('is-video'\)/);
  for(const file of ['legacy/photos.js','legacy/overlays.js','legacy/messages.js','legacy/overlay-bindings.js']){
    const src=read(file);assert.doesNotMatch(src,/setAttribute\(['"]style|insertAdjacentHTML|\beval\s*\(/)
  }
  const html=page();assert.ok(html.includes('.attachment-video-play'));assert.ok(html.includes('.lightbox.is-video'));assert.ok(html.includes('.pending-photo-progress'));
});

test('pending video tile previews mixed gallery and removal cancels work and releases source+poster',()=>{
  const {context,$,run,revoked}=photoContext();const controller=new AbortController();let canceled=0,preview;
  context.openLightbox=(...args)=>preview=args;
  context.pendingPhotos=[{kind:'video',file:{name:'a.mp4',size:20},url:'blob:v',posterUrl:'blob:p',duration:65,preUpload:{controller}},
    {file:{name:'a.jpg',size:10},type:'image/jpeg',url:'blob:img'}];
  context.pendingPhotos[0]._cancelPreview=()=>canceled++;
  run('renderPendingPhotos()');const tile=$('pending-photos').children[0];tile.dispatch('click');
  assert.equal(preview[0],'blob:v');assert.equal(preview[2].length,2);assert.equal(preview[2][0].kind,'video');
  assert.equal(tile.querySelector('.pending-video-duration').textContent,'1:05');
  tile.children.find(n=>n.tagName==='BUTTON').dispatch('click');
  assert.equal(controller.signal.aborted,true);assert.equal(canceled,1);assert.deepEqual(revoked,['blob:v','blob:p']);assert.equal(context.pendingPhotos.length,1);
});

test('native optimistic renderer preserves mixed local/server media without video image loads or prefetch',()=>{
  const {context,run}=photoContext();
  const imageLoads=[],videoLoads=[];
  context.Tatai.net.image=(path,apply)=>{imageLoads.push(path);apply(path);return Promise.resolve(path)};
  context.Tatai.net.loadVideo=path=>{videoLoads.push(path);throw Error('video prefetch forbidden')};
  vm.runInContext(legacy('outbox.js','messages.js'),context);
  const assertMedia=(node,expected)=>{
    const children=node.querySelector('.attachments').children;
    assert.deepEqual(children.map(child=>child.dataset.mediaSrc||child.querySelector('img')?.src),expected);
    assert.deepEqual(node.querySelectorAll('img').map(img=>img.src).filter(src=>src==='blob:v'||/\.(?:mp4|mov)$/.test(src)),[]);
    assert.deepEqual(videoLoads,[]);
  };
  context.item={state:'sending',uploadingPhotos:true,uploadProgress:'上传 50%',photos:[
    {file:{name:'a.jpg'},url:'blob:photo',type:'image/jpeg'},
    {file:{name:'v.mp4',size:1024},kind:'video',url:'blob:v',posterUrl:'blob:poster',duration:12},
    {file:{name:'b.jpg'},url:'blob:photo2',type:'image/jpeg'}]};
  const local=run('optimisticNode(item)');
  assertMedia(local,['blob:photo','blob:v','blob:photo2']);
  assert.equal(local.querySelector('.message-send-state').textContent,'上传 50%');
  assert.deepEqual(imageLoads,['blob:poster']);
  context.item={images:[{url:'/api/a.jpg',alt:'a'},{url:'/api/v.mp4',alt:'clip',poster_url:'/api/v.poster.jpg'},
    {url:'/api/b.jpg',alt:'b'},{url:'/api/v.mov',kind:'video'}]};
  assertMedia(run('optimisticNode(item)'),['/api/a.jpg','/api/v.mp4','/api/b.jpg','/api/v.mov']);
  assert.deepEqual(imageLoads,['blob:poster','/api/a.jpg','/api/v.poster.jpg','/api/b.jpg']);
  assert.doesNotMatch(read('legacy/photos.js'),/optimisticNode\s*=/);
});

test('dismissing native optimistic video releases both source and poster URLs',async()=>{
  const {context,run,revoked}=photoContext({selected:'s',optimisticBySession:new Map(),renderConversation(){},
    fetch:async()=>({ok:true}),serverMessages:[]});
  vm.runInContext(legacy('outbox.js'),context);
  context.item={sessionId:'s',requestId:'r',photos:[{url:'blob:v',posterUrl:'blob:poster'},{url:'blob:photo'}]};
  run('optimisticItems("s").push(item)');
  await run('dismissOutbox(item)');
  assert.deepEqual(revoked,['blob:v','blob:poster','blob:photo']);
  assert.equal(run('optimisticItems("s").length'),0);
});

test('video decode/network failure shows readable errors; close stops local blob playback without download',async()=>{
  const {context,$,run}=lightboxContext();let downloads=0;
  context.Tatai.net.loadVideo=async()=>{downloads++;throw Error('离线，请重试')};
  run("openLightbox('/api/v.mp4','clip')");await tick();assert.match($('lightbox-video-error').textContent,/离线/);assert.equal($('lightbox-video-loading').hidden,true);
  run("openLightbox('blob:local','clip',[{src:'blob:local',kind:'video'}])");await tick();assert.equal(downloads,1);assert.equal($('lightbox-video').src,'blob:local');
  $('lightbox-video').onerror();assert.match($('lightbox-video-error').textContent,/支持此格式/);run('closeLightbox()');assert.equal($('lightbox-video').src,undefined);
});

test('relay request upload observer crosses the bounded stream opener, and pump reports flushed slices',async()=>{
  const relay=read('net/relay.js'),client=read('relay/client.js');
  assert.match(relay,/observeBlobUpload\(parts.body, init\?\.onUploadProgress\)/);
  assert.match(relay,/onUploadProgress: opts\?\.onProgress/);
  assert.match(client,/onUploadProgress = uploadObservers.get\(body\)/);
  assert.match(client,/onDownloadProgress = null/);
  assert.match(client,/await this.#flush\(\);\s*try \{ onUploadProgress\?\.\(\{loaded: offset, total: blob.size\}\)/);
  assert.match(client,/pendingBytes\(streamId\) >= BLOB_HIGH_WATER/);
  // Exercise the unchanged private loop against a deterministic flow-control session.
  const start=client.indexOf('async #sendBlob('),end=client.indexOf('\n  get needsProbe',start);
  let method=client.slice(start,end).replace('async #sendBlob','async sendBlob').replaceAll('this.#','this.');
  const holder=vm.runInNewContext('({'+method+'})',{BLOB_HIGH_WATER:1024*1024,BLOB_SLICE:256*1024,Uint8Array,RelayProtocolError:Error,ErrorCode:{CANCELLED:1}});
  const stream={complete:false},progress=[],parts=[];
  const mock={session:{isOpen:true,pendingBytes:()=>0,sendData:(id,bytes)=>parts.push(bytes.length)},streams:new Map([[1,stream]]),flush:async()=>{}};
  await holder.sendBlob.call(mock,1,stream,new Blob([new Uint8Array(600*1024)]),p=>progress.push(p));
  assert.deepEqual(parts,[256*1024,256*1024,88*1024]);assert.equal(progress.at(-1).loaded,600*1024);assert.equal(progress.at(-1).total,600*1024);
});

test('local poster extraction bounds dimensions, captures metadata and releases decoder; decode failure preserves video',async()=>{
  const {context,run}=photoContext();let decoder,canvas,draws=0;
  context.document.createElement=tag=>{
    if(tag==='video'){decoder=element(tag);decoder.videoWidth=1920;decoder.videoHeight=1080;decoder.duration=65;decoder.readyState=2;
      Object.defineProperty(decoder,'currentTime',{set(){this.seeking=true;queueMicrotask(()=>{this.seeking=false;this.onseeked?.()})}});
      Object.defineProperty(decoder,'src',{set(v){this._src=v;if(v)queueMicrotask(()=>{this.onloadedmetadata?.();this.onloadeddata?.()})},get(){return this._src}});return decoder}
    if(tag==='canvas'){canvas=element(tag);canvas.getContext=()=>({drawImage(){draws++}});canvas.toBlob=fn=>fn(new Blob(['poster'],{type:'image/jpeg'}));return canvas}
    return element(tag)
  };
  context.photo={kind:'video',file:{name:'v.mov'},url:'blob:v'};
  await run('extractPendingVideoPreview(photo)');assert.equal(context.photo.duration,65);assert.ok(context.photo.posterBlob);assert.equal(canvas.width,480);assert.equal(canvas.height,270);assert.equal(draws,1);assert.ok(decoder.pauses);assert.ok(decoder.loads);
  context.document.createElement=tag=>{const el=element(tag);if(tag==='video')Object.defineProperty(el,'src',{set(){queueMicrotask(()=>el.onerror?.())}});return el};
  context.photo={kind:'video',file:{name:'v.mov'},url:'blob:v'};await run('extractPendingVideoPreview(photo)');assert.equal(context.photo.posterBlob,undefined);assert.equal(context.photo.url,'blob:v');
});

test('local extraction waits for decoded seek and rejects black frames without seeding server cache',async()=>{
  for(const black of [false,true]){
    const {context,run,images}=photoContext();let decoder,draws=0;
    context.document.createElement=tag=>{
      const el=element(tag);
      if(tag==='video'){
        decoder=el;el.videoWidth=320;el.videoHeight=240;el.duration=2;el.readyState=2;
        Object.defineProperty(el,'currentTime',{set(){el.seeking=true}});
        Object.defineProperty(el,'src',{set(v){if(v)queueMicrotask(()=>{el.onloadedmetadata?.();el.onloadeddata?.()})}});
      }
      if(tag==='canvas'){
        el.getContext=()=>({drawImage(){draws++},getImageData(){return {data:new Uint8ClampedArray(black?[0,0,0,255]:[0,1,0,255])}}});
        el.toBlob=fn=>fn(new Blob(['poster'],{type:'image/jpeg'}));
      }
      return el
    };
    context.photo={kind:'video',file:{name:'v.mp4'},url:'blob:v',preUpload:{meta:{poster_url:'/api/sessions/s/uploads/v.poster.jpg'}}};
    const preview=run('extractPendingVideoPreviewNow(photo)');await tick();
    assert.equal(decoder.onloadeddata,null);assert.equal(draws,0);
    decoder.onseeked();assert.equal(draws,0);
    decoder.seeking=false;decoder.readyState=1;decoder.onseeked();assert.equal(draws,0);
    decoder.readyState=2;decoder.onseeked();await preview;
    assert.equal(draws,1);assert.equal(Boolean(context.photo.posterBlob),!black);
    assert.equal(Boolean(context.photo.posterUrl),!black);assert.deepEqual(images,[]);
  }
});

test('local extraction captures loaded data only for zero seek or failed seek',async()=>{
  for(const failedSeek of [false,true]){
    const {context,run}=photoContext();let decoder,draws=0;
    context.document.createElement=tag=>{
      const el=element(tag);
      if(tag==='video'){
        decoder=el;Object.assign(el,{videoWidth:320,videoHeight:240,duration:failedSeek?2:0,readyState:1});
        Object.defineProperty(el,'currentTime',{set(){throw Error('seek unavailable')}});
        Object.defineProperty(el,'src',{set(v){if(v)queueMicrotask(()=>{el.onloadedmetadata?.();el.readyState=2;el.onloadeddata?.()})}});
      }
      if(tag==='canvas'){el.getContext=()=>({drawImage(){draws++}});el.toBlob=fn=>fn(new Blob(['poster'],{type:'image/jpeg'}))}
      return el
    };
    context.photo={kind:'video',file:{name:'v.mp4'},url:'blob:v'};
    await run('extractPendingVideoPreviewNow(photo)');assert.equal(draws,1);assert.ok(context.photo.posterBlob);assert.ok(decoder.pauses);
  }
});

test('relay in-flight abort cancels body and does not retain video blob',async()=>{
  const {createRelayTransport}=await import('../web/src/net/relay.js');let started;
  const client={version:2,request:async({signal})=>({status:200,headers:[['content-type','video/mp4']],
    body:{async *[Symbol.asyncIterator](){started=true;yield new Uint8Array([1]);await new Promise((resolve,reject)=>signal.addEventListener('abort',()=>reject(signal.reason),{once:true}))}}})};
  const connection={client,status:{state:'connected',maxStreams:4},whenConnected:async()=>client};
  const transport=createRelayTransport({connection,images:{dispose(){}}}),controller=new AbortController();
  const loading=transport.loadVideo('/api/video',{signal:controller.signal});await tick();assert.ok(started);controller.abort();await assert.rejects(loading,{name:'AbortError'});assert.equal(transport.videos.peek('/api/video'),null);transport.dispose();
});

test('video gallery carries decoded poster and mobile readiness hides loading without extra load',async()=>{
  const {context,$,run}=lightboxContext();
  const card=element('a'),poster=element('img');
  card.dataset={mediaKind:'video',mediaSrc:'/api/v.mp4'};poster.src='blob:poster';poster.currentSrc='blob:decoded-poster';card.append(poster);
  context.container={querySelectorAll:()=>[card,poster]};
  const gallery=run('attachmentGalleryItems(container)');
  assert.equal(gallery[0].poster,'blob:decoded-poster');
  context.gallery=gallery;
  run('openLightbox(gallery[0].src,"clip",gallery)');
  const video=$('lightbox-video'),loading=$('lightbox-video-loading');
  assert.equal(video.poster,'blob:decoded-poster');
  const loads=video.loads;
  for(const callback of ['onloadedmetadata','onloadeddata','oncanplay']){
    loading.hidden=false;video[callback]();assert.equal(loading.hidden,true);
  }
  await tick();assert.equal(video.loads,loads);
  run('closeLightbox()');
  for(const callback of ['onloadedmetadata','onloadeddata','oncanplay'])assert.equal(video[callback],null);
  assert.equal(video.poster,undefined);
});

// Transactional multi-store IDB fake: request callbacks can enqueue more requests before commit.
class FakeVideoIndexedDB {
  constructor() { this.stores=new Map();this.scans=[];this.reads=[];this.writes=[];this.failWrites=0; }
  open() {
    const req={};setImmediate(()=>{
      if(this.disabled){req.error=Error('disabled');req.onerror?.();return}
      req.result={objectStoreNames:{contains:n=>this.stores.has(n)},createObjectStore:n=>this.stores.set(n,new Map()),close(){},
        transaction:(names,mode)=>this.transaction(names,mode)};
      req.onupgradeneeded?.();req.onsuccess?.();
    });return req;
  }
  transaction(names,mode) {
    const namesList=Array.isArray(names)?names:[names];
    const data=new Map(namesList.map(n=>[n,new Map(this.stores.get(n))]));
    const tx={pending:0,ended:false,objectStore:n=>{
      assert.ok(data.has(n));const records=data.get(n);
      const request=work=>{
        const req={};tx.pending++;setImmediate(()=>{
          if(tx.ended)return;
          try{req.result=work();req.onsuccess?.()}catch(error){req.error=tx.error=error;tx.ended=true;req.onerror?.();tx.onerror?.();tx.onabort?.();return}
          tx.pending--;finish();
        });return req;
      };
      return {get:key=>request(()=>{this.reads.push(n);return structuredClone(records.get(key))}),
        put:(value,key)=>request(()=>{
          this.writes.push(n);
          if(this.failWrites>0){this.failWrites--;throw Object.assign(Error('quota'),{name:'QuotaExceededError'})}
          records.set(key,structuredClone(value));return key;
        }),delete:key=>request(()=>records.delete(key)),
        openCursor:()=>{
          this.scans.push(n);let items;const req={};let i=0;
          const step=()=>{tx.pending++;setImmediate(()=>{
            if(tx.ended)return;
            items??=[...records];const item=items[i++];req.result=item?{key:item[0],value:structuredClone(item[1]),continue:step}:null;
            req.onsuccess?.();tx.pending--;finish();
          })};step();return req;
        }};
    },abort(){tx.ended=true;tx.onabort?.()}};
    const finish=()=>{setImmediate(()=>{
      if(tx.ended||tx.pending)return;tx.ended=true;
      if(mode==='readwrite')for(const [n,records]of data)this.stores.set(n,records);
      tx.oncomplete?.();
    })};finish();return tx;
  }
}
const videoPath=n=>'/api/sessions/12345678-1234-1234-1234-123456789abc/uploads/'+String(n).padStart(24,'a')+'.mp4';
const flushVideo=async()=>{for(let i=0;i<30;i++)await tick()};

test('video persistent whitelist is exact; unavailable, disabled and corrupt IDB degrade quietly',async()=>{
  const {createIdbVideoStore,isPersistableVideoPath}=await import('../web/src/net/index.js');
  const p=videoPath(1);
  for(const ext of ['mp4','mov','webm','m4v'])assert.equal(isPersistableVideoPath(p.replace(/mp4$/,ext)),true);
  for(const bad of [p+'?x',p+'\n',p.replace('sessions','drafts'),p.replace('.mp4','.jpg'),p.replace('uploads/','uploads/x'),p.toUpperCase()])assert.equal(isPersistableVideoPath(bad),false);
  assert.equal(createIdbVideoStore({indexedDB:null}),null);
  const idb=new FakeVideoIndexedDB(),store=createIdbVideoStore({indexedDB:idb,maxItemBytes:8,maxBytes:10});
  await store.put(p.replace('sessions','drafts'),new Blob(['v']));assert.equal(idb.stores.size,0);
  await store.put(p,new Blob(['123456789']));assert.equal(idb.stores.size,0);
  await store.put(p,new Blob(['ok']));
  assert.ok(idb.stores.get('blobs').get(p) instanceof Uint8Array);
  idb.stores.get('meta').set(p,{size:99});assert.equal(await store.get(p),null);
  idb.stores.get('blobs').set(p,'corrupt');assert.equal(await store.get(p),null);
  await store.delete(p);assert.equal(idb.stores.get('meta').has(p),false);
  idb.disabled=true;const disabled=createIdbVideoStore({indexedDB:idb,dbName:'disabled'});
  assert.equal(await disabled.get(p),null);await disabled.put(p,new Blob(['v']));await disabled.delete(p);
});

test('dual-store video LRU honors count/bytes, refreshes hot metadata without rewriting bytes or scanning blobs',async()=>{
  const {createIdbVideoStore}=await import('../web/src/net/videos.js');let time=0;
  const idb=new FakeVideoIndexedDB(),store=createIdbVideoStore({indexedDB:idb,maxEntries:2,maxBytes:6,now:()=>++time});
  const a=videoPath(1),b=videoPath(2),c=videoPath(3),d=videoPath(4);
  await store.put(a,new Blob(['aa']));await store.put(b,new Blob(['bb']));
  idb.writes=[];assert.equal(await (await store.get(a)).text(),'aa');assert.deepEqual(idb.writes,['meta']);
  idb.reads=[];await store.put(c,new Blob(['cc']));assert.equal(await store.get(b),null);
  assert.deepEqual(idb.scans,['meta','meta','meta']);
  assert.equal(idb.reads.filter(n=>n==='blobs').length,1); // Only the explicit get(b), never the eviction scan.
  await store.put(d,new Blob(['12345']));assert.equal(idb.stores.get('meta').size,1);
  assert.equal(idb.stores.get('meta').has(d),true);assert.equal(idb.stores.get('blobs').size,1);
});

test('quota failure frees oldest records, retries once, persistent failure never rejects',async()=>{
  const {createIdbVideoStore}=await import('../web/src/net/videos.js');
  const idb=new FakeVideoIndexedDB(),store=createIdbVideoStore({indexedDB:idb});
  await store.put(videoPath(1),new Blob(['old']));idb.failWrites=1;
  await store.put(videoPath(2),new Blob(['new']));assert.equal(await store.get(videoPath(1)),null);
  assert.equal(await (await store.get(videoPath(2))).text(),'new');
  idb.failWrites=10;await store.put(videoPath(3),new Blob(['fail']));assert.equal(idb.failWrites,8);
  assert.equal(await store.get(videoPath(3)),null);
});

test('uploaded and remotely downloaded videos survive fresh transports with zero remote requests',async()=>{
  const {createIdbVideoStore}=await import('../web/src/net/videos.js');
  const {createRelayTransport}=await import('../web/src/net/relay.js');
  const {createNet}=await import('../web/src/net/transport.js');
  const idb=new FakeVideoIndexedDB();let calls=0;
  const client={version:2,request:async()=>{calls++;return {status:200,headers:[['content-type','video/mp4']],body:[new Uint8Array([1,2,3])]}}};
  const connection={client,status:{state:'connected',maxStreams:4},whenConnected:async()=>client};
  const fresh=()=>createRelayTransport({connection,images:{dispose(){}},videoStore:createIdbVideoStore({indexedDB:idb})});
  const a=fresh(),net=createNet(a),blob=new Blob(['local'],{type:'video/mp4'});
  net.seedVideo(videoPath(1),blob);net.seedVideo(videoPath(1),blob);await flushVideo();
  assert.equal(idb.writes.filter(n=>n==='blobs').length,1);
  a.dispose();assert.equal(idb.stores.get('blobs').size,1);
  const b=fresh();assert.match(await b.loadVideo(videoPath(1)),/^blob:/);assert.equal(calls,0);
  await b.loadVideo(videoPath(2));assert.equal(calls,1);await flushVideo();b.dispose();
  const c=fresh();assert.match(await c.loadVideo(videoPath(2)),/^blob:/);assert.equal(calls,1);
  createNet(c).evictVideo(videoPath(2));assert.equal(c.videos.peek(videoPath(2)),null);await flushVideo();
  assert.equal(idb.stores.get('blobs').has(videoPath(2)),false);c.dispose();
});

test('persisted read abort/dispose races never allocate URLs or request remotely; store failures fall back',async()=>{
  const {createVideoCache}=await import('../web/src/net/transport.js');
  const {loadRelayVideo}=await import('../web/src/net/relay.js');
  for(const action of ['abort','dispose']){
    let finish,urls=0;const cache=createVideoCache({store:{get:()=>new Promise(r=>finish=r)},urlApi:{createObjectURL:()=>{urls++;return 'blob:v'},revokeObjectURL(){}}});
    const controller=new AbortController();const pending=loadRelayVideo({videos:cache,path:videoPath(1),opts:{signal:controller.signal},request:()=>assert.fail('no remote request')});
    if(action==='abort')controller.abort();else cache.dispose();finish(new Blob(['v']));
    await assert.rejects(pending,action==='abort'?{name:'AbortError'}:/视频缓存已释放/);assert.equal(urls,0);cache.dispose();
  }
  const cache=createVideoCache({store:{get(){throw Error('read')},put(){throw Error('quota')},delete(){throw Error('delete')}}});
  let calls=0;assert.match(await loadRelayVideo({videos:cache,path:videoPath(1),request:async()=>{calls++;return {ok:true,blob:async()=>new Blob(['v'])}}}),/^blob:/);
  assert.equal(calls,1);cache.evict(videoPath(1));cache.dispose();
});

test('share transport and direct are memory-only; sequential followup seeds media with image fallback',async()=>{
  const {createRelayTransport}=await import('../web/src/net/relay.js');
  const {createDirectTransport}=await import('../web/src/net/direct.js');
  const old=global.indexedDB;let opens=0;global.indexedDB={open(){opens++;throw Error('must not persist')}};
  try{
    const connection={status:{state:'connected'}};
    const share=createRelayTransport({connection,videoStore:null,images:{dispose(){}}});
    const direct=createDirectTransport({fetch(){}});
    for(const transport of [share,direct]){transport.videos.seed(videoPath(1),new Blob(['v']));assert.equal(await transport.videos.loadPersisted(videoPath(1)),null);transport.dispose()}
    assert.equal(opens,0);
  }finally{global.indexedDB=old}
  assert.match(read('shell.js'),/videoStore: isShareRoute \? null : undefined/);
  assert.match(read('legacy/followups.js'),/if\(typeof seedLocalUploadedMedia==='function'\)seedLocalUploadedMedia\(url,photo.file\);\s*else seedLocalUploadedImage\(url,photo.file\)/);
});


test('memory LRU and disposal retain disk bytes; explicit eviction deletes disk-only entries',async()=>{
  const {createIdbVideoStore}=await import('../web/src/net/videos.js');
  const {createVideoCache}=await import('../web/src/net/transport.js');
  const idb=new FakeVideoIndexedDB(),store=createIdbVideoStore({indexedDB:idb}),cache=createVideoCache({store});
  for(let n=1;n<=4;n++){cache.seed(videoPath(n),new Blob([String(n)]));await flushVideo()}
  assert.equal(cache.peek(videoPath(1)),null);assert.equal(idb.stores.get('blobs').size,4);
  assert.equal(cache.evict(videoPath(1)),false);await flushVideo();
  assert.equal(await store.get(videoPath(1)),null);cache.dispose();
  assert.equal(idb.stores.get('blobs').size,3);
});

test('persisted reads update metadata best-effort; injected video caches suppress default IDB creation',async()=>{
  const {createIdbVideoStore}=await import('../web/src/net/videos.js');
  const {createRelayTransport}=await import('../web/src/net/relay.js');
  const idb=new FakeVideoIndexedDB(),store=createIdbVideoStore({indexedDB:idb});
  await store.put(videoPath(1),new Blob(['v']));idb.failWrites=1;
  assert.equal(await (await store.get(videoPath(1))).text(),'v');
  const old=global.indexedDB;global.indexedDB={open(){assert.fail('injected videos must not open IDB')}};
  const videos={peek:()=> 'blob:mock',dispose(){}};
  try{
    const relay=createRelayTransport({connection:{status:{}},videos,images:{dispose(){}}});
    assert.equal(relay.videos,videos);assert.equal(await relay.loadVideo(videoPath(1)),'blob:mock');relay.dispose();
  }finally{global.indexedDB=old}
});
