// Single-session sharing modal (owner side) and guest-mode helpers.

function isShareGuest(){
  return typeof Tatai!=='undefined'&&!!Tatai.shareGuest?.active
}

function shareGuestInfo(){
  return isShareGuest()?(Tatai.shareGuest?.share||null):null
}

const SHARE_EXPIRY_OPTIONS=[
  {id:'1h',label:'1 小时'},
  {id:'24h',label:'24 小时'},
  {id:'7d',label:'7 天'},
  {id:'never',label:'永久有效'},
];

function sharePolicyText(policy){
  if(policy==='trusted')return '完全信任';
  if(policy==='owner_approval')return '需机主审批';
  return '仅纯问答';
}

function formatShareExpiry(ts){
  if(!ts)return '永久有效';
  const diff=Math.round(ts-Date.now()/1000);
  if(diff<=0)return '已过期';
  if(diff<3600)return '约 '+Math.max(1,Math.ceil(diff/60))+' 分钟后过期';
  if(diff<86400)return '约 '+Math.ceil(diff/3600)+' 小时后过期';
  return '约 '+Math.ceil(diff/86400)+' 天后过期';
}

let shareModalEl=null;
let disposeShareModal=null;
let syncShareModal=null;
const shareChangesBySession=new Map();
const creatingShares=new Set();
const SHARE_SETTLE_MS=5000;

function closeSessionShareModal(){
  if(shareModalEl){
    disposeShareModal?.();
    disposeShareModal=null;
    syncShareModal=null;
    shareModalEl.remove();
    shareModalEl=null;
  }
}

function closeStaleShareModal(){
  if(shareModalEl&&typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(shareModalEl.epoch)){
    closeSessionShareModal()
  }
}

async function requestShareChange(path,body){
  const controller=new AbortController();
  const timer=setTimeout(()=>controller.abort(),20000);
  try{
    const response=await fetch(path,{
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify(body),
      signal:controller.signal,
    });
    const data=await readJson(response);
    if(!response.ok)throw Error(data.error||'分享操作失败');
    return data
  }catch(error){
    if(controller.signal.aborted)throw Error('请求超时，请刷新分享列表后重试');
    throw error
  }finally{
    clearTimeout(timer)
  }
}

async function openSessionShareModal(sessionId){
  if(!sessionId||isShareGuest())return;
  const scope=typeof activeComputerScope==='function'?activeComputerScope():'';
  const epoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const scopeKey=JSON.stringify([scope,sessionId]);
  if(shareModalEl?.scopeKey===scopeKey&&shareModalEl?.epoch===epoch)return;
  closeSessionShareModal();
  function changes(){
    return shareChangesBySession.get(scopeKey);
  }
  const task=Array.isArray(tasks)?tasks.find(x=>x.session_id===sessionId):null;
  const isTrae=task?.provider==='trae';
  const isTeam=!!task?.team?.enabled;
  const restrictChatPolicy=isTrae||isTeam;

  const state={
    mode:'chat',
    tool_policy:restrictChatPolicy?'trusted':'readonly',
    expires_in:'24h',
    passcode:'',
    label:'',
    loading:true,
    error:'',
    relayEnabled:true,
    relayOnline:true,
    shares:[],
    justCreated:null,
    justPasscode:'',
  };

  const backdrop=document.createElement('div');
  backdrop.className='share-modal-backdrop';
  backdrop.scopeKey=scopeKey;
  backdrop.epoch=epoch;
  let listRequest=null;
  const sameComputer=()=>typeof isCurrentComputerEpoch!=='function'||isCurrentComputerEpoch(epoch);
  const current=()=>shareModalEl===backdrop&&sameComputer();
  function rememberChange(id,change){
    const items=changes()||new Map();
    if(change){
      items.set(id,change);
      shareChangesBySession.set(scopeKey,items)
    }else{
      items.delete(id);
      if(!items.size)shareChangesBySession.delete(scopeKey)
    }
  }
  function settleChange(id,change){
    change.until=Date.now()+SHARE_SETTLE_MS;
    setTimeout(()=>{if(changes()?.get(id)===change)rememberChange(id,null)},SHARE_SETTLE_MS)
  }
  function visibleShares(){
    const visible=new Map(state.shares.map(item=>[item.share_id,item]));
    for(const [id,change] of changes()||[]){
      if(change.until&&Date.now()>=change.until)continue;
      if(change.revoked)visible.delete(id);
      else if(change.item&&!visible.has(id))visible.set(id,change.item)
    }
    return [...visible.values()]
  }
  function report(error,fallback){
    state.error=error?.message||fallback;
    const toast=globalThis.Tatai?.toast;
    if(toast?.show)toast.show(state.error,'error');
    else if(!current()&&typeof showListNotice==='function')showListNotice(state.error)
  }
  backdrop.id='share-session-modal';
  backdrop.addEventListener('click',e=>{if(e.target===backdrop)closeSessionShareModal()});
  const keyHandler=e=>{
    if(e.key==='Escape')closeSessionShareModal();
  };
  document.addEventListener('keydown',keyHandler);
  disposeShareModal=()=>{
    listRequest?.abort();
    document.removeEventListener('keydown',keyHandler)
  };
  document.body.append(backdrop);
  shareModalEl=backdrop;
  syncShareModal=()=>{render();void loadShares({silent:true})};

  function render(){
    if(!current())return;
    const focused=document.activeElement;
    const field=backdrop.contains?.(focused)?focused.dataset?.shareField:null;
    const selection=field?[focused.selectionStart,focused.selectionEnd]:null;
    const scrollTop=backdrop.querySelector?.('.share-modal-body')?.scrollTop||0;
    backdrop.replaceChildren();
    const modal=document.createElement('div');
    modal.className='share-modal';
    modal.setAttribute('role','dialog');
    modal.setAttribute('aria-modal','true');
    modal.setAttribute('aria-label','分享当前会话');

    const head=document.createElement('div');
    head.className='share-modal-head';
    const headText=document.createElement('div');
    const h2=document.createElement('h2');
    h2.className='share-modal-title';
    h2.textContent='分享当前会话';
    const sub=document.createElement('p');
    sub.className='share-modal-sub';
    sub.textContent=(task?.title||'当前会话')+' · 端到端加密直连本机，仅限此单个会话';
    headText.append(h2,sub);
    const closeBtn=document.createElement('button');
    closeBtn.type='button';
    closeBtn.className='share-modal-close';
    closeBtn.textContent='×';
    closeBtn.setAttribute('aria-label','关闭');
    closeBtn.addEventListener('click',closeSessionShareModal);
    head.append(headText,closeBtn);

    const body=document.createElement('div');
    body.className='share-modal-body';

    if(!state.loading&&!state.relayEnabled){
      const banner=document.createElement('div');
      banner.className='share-banner warn';
      const msg=document.createElement('span');
      msg.textContent='分享链接依赖端到端加密远程中继：请先开启远程访问，再生成可分享给别人的链接。';
      const goBtn=document.createElement('button');
      goBtn.type='button';
      goBtn.className='subtle-button';
      goBtn.textContent='前往开启远程访问';
      goBtn.addEventListener('click',()=>{
        closeSessionShareModal();
        if(typeof Tatai!=='undefined'&&Tatai.settings?.open)Tatai.settings.open('remote');
      });
      banner.append(msg,goBtn);
      body.append(banner);
    }else if(!state.loading&&state.relayEnabled&&!state.relayOnline){
      const banner=document.createElement('div');
      banner.className='share-banner warn';
      banner.textContent='当前中继连接未在线：可以预先生成链接，但对方打开时需你的电脑在线且运行 Tower。';
      body.append(banner);
    }

    if(state.error){
      const errBox=document.createElement('div');
      errBox.className='share-banner error';
      errBox.setAttribute('role','alert');
      errBox.textContent=state.error;
      body.append(errBox);
    }

    // --- Create new share link form ---
    const createSec=document.createElement('div');
    createSec.className='share-section';
    const createTitle=document.createElement('h3');
    createTitle.className='share-section-title';
    createTitle.textContent='创建分享链接';
    createSec.append(createTitle);

    const modeSeg=document.createElement('div');
    modeSeg.className='share-seg';
    for(const opt of [
      {id:'chat',title:'查看并对话',desc:'对方可实时查看内容，并直接在本会话继续和模型协作'},
      {id:'view',title:'仅查看',desc:'对方只能实时浏览历史与新增消息，无法发送任何追问'},
    ]){
      const btn=document.createElement('button');
      btn.type='button';
      btn.className='share-seg-btn';
      btn.setAttribute('aria-pressed',String(state.mode===opt.id));
      const strong=document.createElement('strong');
      strong.textContent=opt.title;
      const span=document.createElement('span');
      span.textContent=opt.desc;
      btn.append(strong,span);
      btn.addEventListener('click',()=>{state.mode=opt.id;render()});
      modeSeg.append(btn);
    }
    createSec.append(modeSeg);

    if(state.mode==='chat'){
      const polLabel=document.createElement('div');
      polLabel.className='share-section-title';
      polLabel.textContent='访客工具安全边界';
      createSec.append(polLabel);

      const polGrid=document.createElement('div');
      polGrid.className='share-policy-grid';
      for(const opt of [
        {id:'readonly',title:'仅纯问答',desc:'禁止改文件与跑命令，仅分析上下文回复',disabled:restrictChatPolicy},
        {id:'owner_approval',title:'需机主审批',desc:'改文件/跑命令发你电脑与飞书审批，访客不可自批',disabled:restrictChatPolicy},
        {id:'trusted',title:'完全信任',desc:'沿用当前会话执行权限（仍严格锁死在单会话内）',disabled:false},
      ]){
        const btn=document.createElement('button');
        btn.type='button';
        btn.className='share-policy-btn';
        btn.disabled=opt.disabled;
        btn.setAttribute('aria-pressed',String(state.tool_policy===opt.id));
        const strong=document.createElement('strong');
        strong.textContent=opt.title;
        const span=document.createElement('span');
        span.textContent=opt.desc;
        btn.append(strong,span);
        btn.addEventListener('click',()=>{if(!opt.disabled){state.tool_policy=opt.id;render()}});
        polGrid.append(btn);
      }
      createSec.append(polGrid);
      if(restrictChatPolicy){
        const note=document.createElement('div');
        note.className='share-banner info';
        note.textContent=(isTrae?'TRAE 会话':'多 Agent 协同会话')+'暂仅支持「仅查看」或「完全信任」模式；如不想放开工具权限，请切换为「仅查看」。';
        createSec.append(note);
      }
    }

    const expRow=document.createElement('div');
    expRow.className='share-chips';
    for(const opt of SHARE_EXPIRY_OPTIONS){
      const chip=document.createElement('button');
      chip.type='button';
      chip.className='share-chip';
      chip.textContent=opt.label;
      chip.setAttribute('aria-pressed',String(state.expires_in===opt.id));
      chip.addEventListener('click',()=>{state.expires_in=opt.id;render()});
      expRow.append(chip);
    }
    createSec.append(expRow);

    const extraRow=document.createElement('div');
    extraRow.className='share-row-2';

    const passField=document.createElement('div');
    passField.className='share-field';
    const passLabel=document.createElement('label');
    passLabel.textContent='访问口令（可选，不写入链接）';
    const passInput=document.createElement('input');
    passInput.type='text';
    passInput.maxLength=64;
    passInput.dataset.shareField='passcode';
    passInput.placeholder='留空则凭链接直接进入';
    passInput.value=state.passcode;
    passInput.addEventListener('input',e=>{state.passcode=e.target.value});
    passField.append(passLabel,passInput);

    const labelField=document.createElement('div');
    labelField.className='share-field';
    const lblLabel=document.createElement('label');
    lblLabel.textContent='分享备注（可选）';
    const lblInput=document.createElement('input');
    lblInput.type='text';
    lblInput.maxLength=60;
    lblInput.dataset.shareField='label';
    lblInput.placeholder='例如：发给前端同学联调';
    lblInput.value=state.label;
    lblInput.addEventListener('input',e=>{state.label=e.target.value});
    labelField.append(lblLabel,lblInput);

    extraRow.append(passField,labelField);
    createSec.append(extraRow);

    const submitRow=document.createElement('div');
    submitRow.className='share-create-actions';
    const createBtn=document.createElement('button');
    const creating=creatingShares.has(scopeKey);
    createBtn.type='button';
    createBtn.className='send'+(creating?' is-action-busy':'');
    createBtn.disabled=creating||!state.relayEnabled;
    createBtn.textContent=creating?'正在生成…':'生成分享链接';
    createBtn.addEventListener('click',createShare);
    submitRow.append(createBtn);
    createSec.append(submitRow);
    body.append(createSec);

    if(state.justCreated?.url){
      const box=document.createElement('div');
      box.className='share-created-box';
      const headLine=document.createElement('div');
      headLine.className='share-created-head';
      headLine.textContent='已生成端到端加密分享链接';
      const urlRow=document.createElement('div');
      urlRow.className='share-url-row';
      const urlInput=document.createElement('input');
      urlInput.type='text';
      urlInput.readOnly=true;
      urlInput.className='share-url-input';
      urlInput.value=state.justCreated.url;
      urlInput.addEventListener('focus',()=>urlInput.select());
      const copyBtn=document.createElement('button');
      copyBtn.type='button';
      copyBtn.className='send';
      copyBtn.textContent='复制链接';
      copyBtn.addEventListener('click',async()=>{
        const ok=await copyText(state.justCreated.url);
        copyBtn.textContent=ok?'已复制':'复制失败';
        setTimeout(()=>{copyBtn.textContent='复制链接'},1500);
      });
      urlRow.append(urlInput,copyBtn);
      if(state.justPasscode){
        const copyBoth=document.createElement('button');
        copyBoth.type='button';
        copyBoth.className='subtle-button';
        copyBoth.textContent='复制链接+口令';
        copyBoth.addEventListener('click',async()=>{
          const ok=await copyText('会话分享链接：'+state.justCreated.url+'\n访问口令：'+state.justPasscode);
          copyBoth.textContent=ok?'已复制':'复制失败';
          setTimeout(()=>{copyBoth.textContent='复制链接+口令'},1500);
        });
        urlRow.append(copyBoth);
      }
      const note=document.createElement('div');
      note.className='share-created-note';
      note.textContent='密钥仅保存在链接 # 后，云端中继不接触任何对话明文；对方访问需你的电脑在线。';
      box.append(headLine,urlRow,note);
      body.append(box);
    }

    // --- Active shares list for this session ---
    const listSec=document.createElement('div');
    listSec.className='share-section';
    const listTitle=document.createElement('h3');
    listTitle.className='share-section-title';
    const shares=visibleShares();
    listTitle.textContent='本会话生效中的分享链接（'+shares.length+'）';
    listSec.append(listTitle);

    if(state.loading&&!shares.length){
      const emp=document.createElement('div');
      emp.className='share-empty';
      emp.textContent='正在读取分享记录…';
      listSec.append(emp);
    }else if(!shares.length){
      const emp=document.createElement('div');
      emp.className='share-empty';
      emp.textContent='暂无生效中的分享链接。';
      listSec.append(emp);
    }else{
      const listEl=document.createElement('div');
      listEl.className='share-list';
      for(const item of shares){
        const row=document.createElement('div');
        row.className='share-item';
        const main=document.createElement('div');
        main.className='share-item-main';
        const top=document.createElement('div');
        top.className='share-item-top';
        const lbl=document.createElement('span');
        lbl.className='share-item-label';
        lbl.textContent=item.label||'未命名分享';
        top.append(lbl);
        const modeTag=document.createElement('span');
        modeTag.className='share-tag'+(item.mode==='chat'?' chat':'');
        modeTag.textContent=item.mode==='chat'?('可对话 · '+sharePolicyText(item.tool_policy)):'仅查看';
        top.append(modeTag);
        if(item.has_passcode){
          const lockTag=document.createElement('span');
          lockTag.className='share-tag lock';
          lockTag.textContent='需口令';
          top.append(lockTag);
        }
        if(item.online_guests>0){
          const liveTag=document.createElement('span');
          liveTag.className='share-tag online';
          liveTag.textContent=item.online_guests+' 人在线';
          top.append(liveTag);
        }
        const meta=document.createElement('div');
        meta.className='share-item-meta';
        meta.textContent=formatShareExpiry(item.expires_at)+' · 已访问 '+(item.access_count||0)+' 次';
        main.append(top,meta);

        const acts=document.createElement('div');
        acts.className='share-item-actions';
        if(item.url){
          const cp=document.createElement('button');
          cp.type='button';
          cp.className='subtle-button';
          cp.textContent='复制链接';
          cp.addEventListener('click',async()=>{
            const ok=await copyText(item.url);
            cp.textContent=ok?'已复制':'失败';
            setTimeout(()=>{cp.textContent='复制链接'},1200);
          });
          acts.append(cp);
        }
        const rev=document.createElement('button');
        rev.type='button';
        rev.className='subtle-button share-revoke-btn';
        rev.textContent='撤销';
        rev.addEventListener('click',()=>revokeOne(item.share_id));
        acts.append(rev);

        row.append(main,acts);
        listEl.append(row);
      }
      listSec.append(listEl);
    }
    body.append(listSec);

    modal.append(head,body);
    backdrop.append(modal);
    body.scrollTop=scrollTop;
    if(field){
      const input=field==='passcode'?passInput:lblInput;
      input.focus?.({preventScroll:true});
      input.setSelectionRange?.(...selection)
    }
  }

  async function loadShares({silent=false}={}){
    if(!current())return;
    listRequest?.abort();
    const controller=new AbortController();
    listRequest=controller;
    if(!silent){
      state.loading=true;
      render()
    }
    try{
      const data=await fetchBoardJson('/api/shares?session_id='+encodeURIComponent(sessionId),{signal:controller.signal});
      if(!current()||controller!==listRequest||controller.signal.aborted)return;
      state.shares=Array.isArray(data.shares)?data.shares:[];
      state.relayEnabled=data.relay_enabled!==false;
      state.relayOnline=data.relay_online!==false
    }catch(error){
      if(current()&&controller===listRequest&&!controller.signal.aborted&&!silent){
        state.error='读取分享列表失败：'+(error?.message||'请稍后重试')
      }
    }finally{
      if(current()&&controller===listRequest&&!controller.signal.aborted){
        state.loading=false;
        render()
      }
    }
  }

  async function createShare(){
    if(!current()||creatingShares.has(scopeKey)||!state.relayEnabled)return;
    creatingShares.add(scopeKey);
    state.error='';
    render();
    const submittedPasscode=state.passcode,submittedLabel=state.label;
    try{
      const chosenPasscode=String(submittedPasscode||'').trim();
      const data=await requestShareChange('/api/sessions/'+encodeURIComponent(sessionId)+'/shares',{
        mode:state.mode,
        tool_policy:state.mode==='view'?'readonly':state.tool_policy,
        expires_in:state.expires_in,
        passcode:chosenPasscode,
        label:String(submittedLabel||'').trim(),
      });
      if(data.share?.share_id){
        const item=data.share;
        state.shares=[item,...state.shares.filter(share=>share.share_id!==item.share_id)];
        const change={item};
        rememberChange(item.share_id,change);
        settleChange(item.share_id,change)
      }
      state.justCreated=data.share||null;
      state.justPasscode=chosenPasscode;
      if(state.passcode===submittedPasscode)state.passcode='';
      if(state.label===submittedLabel)state.label='';
      if(current()&&state.justCreated?.url)copyText(state.justCreated.url).catch(()=>{});
      if(!current())globalThis.Tatai?.toast?.show?.('分享链接已生成，可在会话的分享列表中查看','success')
    }catch(error){
      report(error,'生成分享链接失败')
    }finally{
      creatingShares.delete(scopeKey);
      if(shareModalEl?.scopeKey===scopeKey)syncShareModal?.()
    }
  }

  async function revokeOne(shareId){
    if(!current()||changes()?.get(shareId)?.revoked)return;
    const previousItem=visibleShares().find(item=>item.share_id===shareId);
    if(!previousItem)return;
    const change={revoked:true};
    rememberChange(shareId,change);
    state.error='';
    const previousLink=state.justCreated?.share_id===shareId?state.justCreated:null;
    const previousPasscode=state.justPasscode;
    if(previousLink){
      state.justCreated=null;
      state.justPasscode=''
    }
    render();
    try{
      await requestShareChange('/api/shares/'+encodeURIComponent(shareId)+'/revoke',{});
      state.shares=state.shares.filter(item=>item.share_id!==shareId);
      settleChange(shareId,change)
    }catch(error){
      const restored={item:previousItem};
      rememberChange(shareId,restored);
      settleChange(shareId,restored)
      if(!state.justCreated&&previousLink){
        state.justCreated=previousLink;
        state.justPasscode=previousPasscode
      }
      report(error,'撤销失败')
    }finally{
      if(shareModalEl?.scopeKey===scopeKey)syncShareModal?.()
    }
  }

  await loadShares();
}
