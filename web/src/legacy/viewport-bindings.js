// Event wiring of the prompt box and the mobile viewport.

// Natural keyboard dismissal when tapping blank conversation space or dragging vertically >22px.
function setupConversationKeyboardDismiss(convEl){
  if(!convEl||typeof convEl.addEventListener!=='function')return;
  let touchStartY=null;
  convEl.addEventListener('click',event=>{
    if(!textEntryFocused())return;
    if(window.getSelection?.()?.toString?.())return;
    if(event.target?.closest?.('a,button,summary,input,textarea,select,img,.file-code-ref,.next-step'))return;
    document.activeElement?.blur?.()
  });
  convEl.addEventListener('touchstart',event=>{touchStartY=event.touches?.[0]?.clientY??null},{passive:true});
  convEl.addEventListener('touchmove',event=>{
    if(touchStartY===null||!textEntryFocused())return;
    const y=event.touches?.[0]?.clientY;
    if(Number.isFinite(y)&&Math.abs(touchStartY-y)>22){touchStartY=null;document.activeElement?.blur?.()}
  },{passive:true});
  const clearTouch=()=>{touchStartY=null};
  convEl.addEventListener('touchend',clearTouch,{passive:true});
  convEl.addEventListener('touchcancel',clearTouch,{passive:true})
}
if(typeof conversation!=='undefined')setupConversationKeyboardDismiss(conversation);

const mobileComposerActionIds=['approval','confirmation-review','question-panel','reopen-question-btn'];
let mobileChromeSessionKey;

function mobileChromeVisible(id){
  const el=$(id);
  return el&&!el.hidden?el:null
}

function mobileComposerAttention(){
  if(mobileChromeVisible('team-gate-ruling-bar'))return '待裁决';
  if($('followup-state')?.classList.contains('error')||$('photo-error')?.textContent.trim()||mobileChromeVisible('retry-turn-btn'))return '请检查';
  return mobileComposerActionIds.some(id=>!!mobileChromeVisible(id))?'待处理':''
}

function toggleMobileChromeClass(el,name,enabled){
  if(!el||el.classList.contains(name)===enabled)return;
  el.classList.toggle(name,enabled);
  if(typeof conversationScroller!=='undefined')conversationScroller?.keepBottomIfNear?.()
}

function setMobileAuxOpen(open){
  toggleMobileChromeClass($('shell'),'mobile-aux-open',open);
  $('mobile-aux-toggle')?.setAttribute('aria-expanded',String(open));
  if(!open&&mobileChromeVisible('chat-search-bar')&&typeof closeChatSearch==='function')closeChatSearch();
  if(!open&&mobileChromeVisible('detail-more-menu')&&typeof closeDetailMore==='function')closeDetailMore()
}

function setMobileHeaderCollapsed(collapsed){
  if(collapsed)setMobileAuxOpen(false);
  toggleMobileChromeClass($('shell'),'mobile-header-collapsed',collapsed);
  $('mobile-header-restore')?.setAttribute('aria-expanded',String(!collapsed))
}

function setMobileComposerToolsOpen(open){
  toggleMobileChromeClass($('composer-area'),'mobile-composer-tools-open',open);
  $('mobile-composer-tools-toggle')?.setAttribute('aria-expanded',String(open));
  if(!open){
    if(mobileChromeVisible('settings-panel')&&typeof closeSettings==='function')closeSettings();
    if(mobileChromeVisible('permission-panel'))globalThis.Tatai?.approvals?.closePermissionPanel?.()
  }
  if(typeof schedulePromptResize==='function')schedulePromptResize()
}

function setMobileComposerCollapsed(collapsed){
  if(collapsed&&mobileComposerAttention())return false;
  if(collapsed){
    if($('composer-area')?.contains(document.activeElement))document.activeElement.blur?.();
    if(typeof closeTeamMentionPopover==='function')closeTeamMentionPopover();
    setMobileComposerToolsOpen(false)
  }
  toggleMobileChromeClass($('shell'),'mobile-composer-collapsed',collapsed);
  $('mobile-compose-fab')?.setAttribute('aria-expanded',String(!collapsed));
  return true
}

function updateMobileChromeButton(button,label,tone=''){
  if(button.firstElementChild.textContent!==label)button.firstElementChild.textContent=label;
  if(button.dataset.tone!==tone)button.dataset.tone=tone
}

function refreshMobileChromeSummary(sessionKey,collapsibleWorktree,worktreeBlocked){
  const shell=$('shell'),aux=$('mobile-aux-toggle');
  if(!shell||!aux)return;
  if(sessionKey!==mobileChromeSessionKey){
    mobileChromeSessionKey=sessionKey;
    setMobileHeaderCollapsed(false);
    setMobileAuxOpen(false);
    setMobileComposerToolsOpen(false);
    setMobileComposerCollapsed(false)
  }

  const flow=mobileChromeVisible('team-flow-bar');
  const acceptance=mobileChromeVisible('team-acceptance-bar');
  const watches=mobileChromeVisible('detail-watches');
  const passed=acceptance?.querySelector('.team-acceptance-count.is-pass')?.textContent.match(/\d+\/\d+/)?.[0];
  const fuse=mobileChromeVisible('team-gate-ruling-bar')||flow?.querySelector('.gate-fuse_warning');
  const flowTone=flow?.dataset.tone;
  const flowLabel=fuse?'熔断':({running:'编排中',paused:'编排暂停',failed:'编排异常'})[flowTone]||'编排';
  const watchActive=!!watches?.querySelector?.('.async-watch-tag[data-tone="watching"]');
  const watchLabel=watches?(watchActive?'守望中':'守望已暂停'):'';
  const summary=[flow||fuse?flowLabel:'',acceptance?'验收'+(passed?' '+passed:''):'',watchLabel].filter(Boolean).join(' · ')
    ||(collapsibleWorktree?(worktreeBlocked?'隔离受阻':'隔离'):'');
  const tone=fuse?'failed':flowTone||(watches?(watchActive?'watching':'paused'):(worktreeBlocked?'paused':''));
  updateMobileChromeButton(aux,summary||'信息',tone);
  updateMobileChromeButton($('mobile-header-restore'),summary||'展开顶栏',tone);

  const attention=mobileComposerAttention();
  const queued=mobileChromeVisible('queued-panel')&&Number($('queued-count')?.textContent);
  const tools=$('mobile-composer-tools-toggle');
  const collapse=$('mobile-composer-collapse');
  const fab=$('mobile-compose-fab');
  const queueLabel=queued?'排队 '+queued:'';
  updateMobileChromeButton(tools,attention||queueLabel,attention?'failed':queued?'running':'');
  tools.setAttribute('aria-label',['输入工具',attention,queueLabel].filter(Boolean).join(' · '));
  updateMobileChromeButton(fab,queued?'回复 · '+queueLabel:'回复',queued?'running':'');
  collapse.disabled=!!attention;
  if((attention||shell.classList.contains('keyboard-open'))&&shell.classList.contains('mobile-composer-collapsed')){
    setMobileComposerCollapsed(false)
  }
}

function wideWorktreeSummary(worktree,blocked){
  if(!worktree)return [];
  const branch=worktree.querySelector('.worktree-badge-branch');
  const deploy=worktree.querySelector('.worktree-deploy-handoff [role="alert"],.worktree-deploy-handoff [role="status"]');
  const postCommit=worktree.querySelector('.worktree-post-deploy-commit');
  const blockedMerge=worktree.querySelector('.worktree-auto-merge-blocked [role]');
  const merge=worktree.querySelector('.worktree-auto-merge-queued,.worktree-auto-merge-result,.worktree-lifecycle-neutral[role="status"],.worktree-repo-lease [role="status"]');
  const deployText=deploy?.textContent.trim()||'';
  const deployBlocked=deploy?.getAttribute('role')==='alert';
  const commitBlocked=postCommit?.getAttribute('role')==='alert';
  let label='',tone='';
  if(deployBlocked||blocked||commitBlocked){
    label=deployBlocked?'部署受阻':commitBlocked?'部署后提交受阻':blockedMerge?'合回受阻':'隔离受阻';
    tone='failed'
  }else if(deployText){
    const running=/正在/.test(deployText);
    const done=/已完成|已部署|上线/.test(deployText);
    label=running?'部署中':/等待|排队/.test(deployText)?'部署排队':done?'部署完成':deployText;
    tone=running?'running':done?'done':''
  }else if(postCommit){
    const done=postCommit.classList.contains('worktree-auto-merge-success');
    label=done?'部署后已提交':'部署后提交中';
    tone=done?'done':'running'
  }else if(merge){
    const rawMerge=merge.textContent.trim();
    label=merge.classList.contains('worktree-auto-merge-queued')?'合回排队'
      :rawMerge.replace(/\s*·\s*(?:今天\s+|\d{2}-\d{2}\s+)\d{2}:\d{2}$/,'');
    tone=merge.classList.contains('worktree-auto-merge-success')?'done':'running'
  }
  const branchText=branch?.textContent.trim().replace(/^wt\s+/,'');
  const checkout=worktree.querySelector('.worktree-main-readonly')?'主仓只读':!branch?'主仓状态':branch.classList.contains('worktree-badge-readonly')?'外部 Worktree':'隔离';
  return [[label||checkout,branchText].filter(Boolean).join(' · '),tone,
    [branch?.title,commitBlocked?label:deployText||blockedMerge?.textContent.trim()||merge?.textContent.trim()].filter(Boolean).join(' · ')]
}

function wideWatchesSummary(watches){
  if(!watches)return [];
  const cards=Array.from(watches.querySelectorAll('.detail-watch-card'));
  if(!cards.length)return ['守望中','watching','异步守望'];
  let active=0,paused=0,errored=0;
  const names=[];
  for(const card of cards){
    const name=card.querySelector?.('strong')?.textContent?.trim();
    if(name)names.push(name);
    if(card.querySelector?.('.async-watch-tag[data-tone="error"]'))errored++;
    else if(card.querySelector?.('.async-watch-tag[data-tone="watching"]'))active++;
    else paused++
  }
  const tone=errored?'failed':active?'watching':'paused';
  if(cards.length===1){
    const status=errored?'守望异常':active?'守望中':'守望已暂停';
    const progress=cards[0].querySelector?.('.async-watch-progress')?.textContent?.trim()||'';
    const name=names[0]||'';
    return [[status,progress||name].filter(Boolean).join(' · '),tone,[status,name,progress].filter(Boolean).join(' · ')]
  }
  const label=errored?(active?`守望异常 ${errored} · 守望中 ${active}`:`守望异常 · ${cards.length} 项`):active&&paused?`守望中 ${active} · 已暂停 ${paused}`:active?`守望中 · ${active} 项`:`守望已暂停 · ${paused} 项`;
  return [label,tone,[label,names.join(' / ')].filter(Boolean).join(' · ')]
}

function setupCollapsibleChrome(){
  if(typeof document==='undefined'||typeof document.createElement!=='function'||typeof matchMedia!=='function')return;
  const shell=$('shell'),head=$('detail-head'),area=$('composer-area'),form=$('form');
  const detail=head?.parentElement;
  if(!shell||!detail||!area||!form||$('mobile-aux-toggle')||$('detail-info-bar'))return;
  const mobile=matchMedia('(max-width:760px)');
  const wide=matchMedia('(min-width:761px)');
  const sidebarClose=$('sidebar-collapse-btn'),sidebarOpen=$('sidebar-expand-btn'),sidebarEmptyOpen=$('sidebar-empty-expand-btn');
  const sidebarStorageKey='tower_sidebar_collapsed';
  let sidebarCollapsed=false;
  try{sidebarCollapsed=localStorage.getItem(sidebarStorageKey)==='1'}catch{}
  let observer,wideToggle,wideAction,wideBadges,wideSessionKey;

  function setSidebarCollapsed(collapsed,{persist=true}={}){
    sidebarCollapsed=collapsed;
    const active=wide.matches&&collapsed;
    toggleMobileChromeClass(shell,'is-sidebar-collapsed',active);
    const expanded=String(!active);
    for(const [control,hidden] of [[sidebarClose,!wide.matches||active],
      [sidebarOpen,!active||head.hidden],[sidebarEmptyOpen,!active||!head.hidden]]){
      if(!control)continue;
      if(control.hidden!==hidden)control.hidden=hidden;
      if(control.getAttribute('aria-expanded')!==expanded)control.setAttribute('aria-expanded',expanded)
    }
    if(persist){try{localStorage.setItem(sidebarStorageKey,collapsed?'1':'0')}catch{}}
  }

  function toggleSidebar(){
    if(!wide.matches)return;
    setSidebarCollapsed(!sidebarCollapsed);
    const next=sidebarCollapsed?(head.hidden?sidebarEmptyOpen:sidebarOpen):sidebarClose;
    next?.focus({preventScroll:true})
  }
  for(const control of [sidebarClose,sidebarOpen,sidebarEmptyOpen])control?.addEventListener('click',toggleSidebar);
  if(sidebarClose)document.addEventListener('keydown',event=>{
    if(!wide.matches||event.defaultPrevented||event.isComposing||event.keyCode===229||event.repeat||event.altKey||
      !(event.metaKey||event.ctrlKey)||(event.key!=='\\'&&event.code!=='Backslash'))return;
    const focus=document.activeElement;
    if(focus?.isContentEditable||focus?.matches?.('input,textarea,select'))return;
    event.preventDefault();
    toggleSidebar()
  });

  function setWideInfoOpen(open){
    toggleMobileChromeClass(shell,'wide-info-open',open);
    const expanded=String(open);
    if(wideToggle.getAttribute('aria-expanded')!==expanded)wideToggle.setAttribute('aria-expanded',expanded);
    const label=open?'收起详情':'展开详情';
    if(wideAction.textContent!==label)wideAction.textContent=label
  }

  function mountWide(){
    wideToggle=button('detail-info-bar','','worktree-detail team-flow-bar team-acceptance-bar detail-watches','⌄',()=>{
      setWideInfoOpen(!shell.classList.contains('wide-info-open'))
    },'detail-info-bar wide-only-ctrl');
    const summary=wideToggle.firstElementChild;
    summary.className='detail-info-summary';
    wideBadges=['worktree','flow','acceptance','watches'].map(kind=>{
      const badge=document.createElement('span');
      badge.className='detail-info-badge detail-info-'+kind;
      summary.append(badge);
      return badge
    });
    wideAction=document.createElement('span');
    wideAction.className='detail-info-action';
    wideToggle.insertBefore(wideAction,wideToggle.children[1]);
    detail.insertBefore(wideToggle,$('detail-watches')||$('worktree-detail')||head.nextElementSibling||null);
    shell.classList.add('wide-chrome-ready')
  }

  function syncWide(sessionKey,collapsibleWorktree,worktreeBlocked){
    if(!wideToggle)mountWide();
    const flow=mobileChromeVisible('team-flow-bar');
    const acceptance=mobileChromeVisible('team-acceptance-bar');
    const watches=mobileChromeVisible('detail-watches');
    wideToggle.hidden=head.hidden||!(collapsibleWorktree||flow||acceptance||watches);
    if(wideToggle.hidden||sessionKey!==wideSessionKey)setWideInfoOpen(false);
    wideSessionKey=sessionKey;
    if(wideToggle.hidden)return;
    const flowLabel=flow?.querySelector('.team-flow-headline')?.textContent.trim()||'编队';
    const flowMetrics=[];
    if(flow){
      const seenMetrics=new Set();
      for(const chip of flow.querySelectorAll('.team-flow-meta .team-flow-chip')){
        const metric=chip.textContent.trim();
        if(!metric||seenMetrics.has(metric))continue;
        const core=metric.replace(/^(?:已|共)\s*/,'');
        if(flowLabel.includes(metric)||(core&&flowLabel.includes(core)))continue;
        if((/流转/.test(metric)&&/流转/.test(flowLabel))||(/终验/.test(metric)&&/终验/.test(flowLabel))||(/人工采纳/.test(metric)&&/人工采纳/.test(flowLabel)))continue;
        seenMetrics.add(metric);
        flowMetrics.push(metric)
      }
    }
    const count=acceptance?.querySelector('.team-acceptance-count')?.textContent.trim();
    const acceptanceLabel=[acceptance?.querySelector('.team-acceptance-title')?.textContent.trim()||'验收清单',count].filter(Boolean).join(' · ');
    const summaries=[wideWorktreeSummary(collapsibleWorktree,worktreeBlocked),
      flow?[[flowLabel,...flowMetrics].filter(Boolean).join(' · '),flow.dataset.tone]:[],
      acceptance?[acceptanceLabel,acceptance.querySelector('.team-acceptance-count.is-fail')?'failed':'']:[],
      wideWatchesSummary(watches)];
    for(const [i,[label='',tone='',title='']] of summaries.entries()){
      const badge=wideBadges[i];
      badge.hidden=!label;
      if(badge.textContent!==label)badge.textContent=label;
      if(badge.title!==(title||label))badge.title=title||label;
      if(badge.dataset.tone!==tone)badge.dataset.tone=tone
    }
  }

  function sync(){
    setSidebarCollapsed(sidebarCollapsed,{persist:false});
    if(!mobile.matches&&!wide.matches)return;
    const sessionKey=JSON.stringify([
      typeof currentComputerEpoch==='function'?currentComputerEpoch():'',
      typeof selected==='undefined'?null:selected,
      typeof draft==='undefined'?null:draft?.id
    ]);
    const worktree=$('worktree-detail');
    const collapsibleWorktree=worktree&&!worktree.hidden&&worktree.dataset?.integrator!=='true'&&worktree.dataset?.waiting!=='true'?worktree:null;
    const worktreeBlocked=!!collapsibleWorktree?.querySelector('.worktree-auto-merge-blocked,.worktree-danger');
    if(mobile.matches){
      if(!$('mobile-aux-toggle'))mountMobile();
      refreshMobileChromeSummary(sessionKey,collapsibleWorktree,worktreeBlocked)
    }
    if(wide.matches)syncWide(sessionKey,collapsibleWorktree,worktreeBlocked);
    if(typeof MutationObserver!=='function')return;
    observer??=new MutationObserver(records=>{
      if(records.every(record=>record.target.closest?.('.mobile-only-ctrl,.wide-only-ctrl')))return;
      sync()
    });
    // Selection updates detail-id even when the detail pane stays open.
    observer.observe(shell,{attributes:true,attributeFilter:['class']});
    observer.observe(detail,{childList:true});
    observer.observe(head,{attributes:true,attributeFilter:['hidden']});
    const detailId=$('detail-id');
    if(detailId)observer.observe(detailId,{childList:true});
    if(worktree){
      const attributeFilter=['hidden','data-integrator','data-waiting'];
      if(wide.matches)attributeFilter.push('class','role','title');
      observer.observe(worktree,{childList:true,subtree:true,characterData:wide.matches,attributes:true,attributeFilter})
    }
    const watches=$('detail-watches');
    if(watches){
      observer.observe(watches,{childList:true,subtree:true,characterData:wide.matches,attributes:true,attributeFilter:['hidden','data-tone']})
    }
    if(mobile.matches){
      observer.observe(area,{subtree:true,childList:true,characterData:true,attributes:true,attributeFilter:['hidden','class']});
      const flow=$('team-flow-bar'),acceptance=$('team-acceptance-bar');
      if(flow)observer.observe(flow,{attributes:true,attributeFilter:['hidden','data-tone']});
      if(acceptance)observer.observe(acceptance,{childList:true,attributes:true,attributeFilter:['hidden']})
    }
    if(wide.matches){
      for(const bar of [$('team-flow-bar'),$('team-acceptance-bar')]){
        if(bar)observer.observe(bar,{childList:true,subtree:true,characterData:true,attributes:true,
          attributeFilter:['hidden','class','data-tone']})
      }
    }
  }
  function button(id,label,controls,icon,click,className='mobile-only-ctrl'){
    const el=document.createElement('button');
    el.type='button';
    el.id=id;
    el.className=className;
    if(label)el.setAttribute('aria-label',label);
    el.setAttribute('aria-controls',controls);
    const caption=document.createElement('span');
    caption.className='mobile-chrome-label';
    const glyph=document.createElement('span');
    glyph.className='mobile-chrome-icon';
    glyph.setAttribute('aria-hidden','true');
    if(typeof icon==='string')glyph.textContent=icon;
    else glyph.append(icon);
    el.append(caption,glyph);
    el.addEventListener('click',click);
    return el
  }
  function mountMobile(){
    const aux=button('mobile-aux-toggle','','detail-context-usage detail-watches team-flow-bar team-acceptance-bar worktree-detail','⌄',()=>{
      setMobileAuxOpen(!shell.classList.contains('mobile-aux-open'))
    });
    const hideHead=button('mobile-header-collapse','收起顶栏','detail-head','⌃',()=>{
      setMobileHeaderCollapsed(true);
      restoreHead.focus({preventScroll:true})
    });
    const restoreHead=button('mobile-header-restore','','detail-head','⌄',()=>{
      setMobileHeaderCollapsed(false);
      aux.focus({preventScroll:true})
    });
    const svgNamespace='http://www.w3.org/2000/svg';
    const toolsIcon=document.createElementNS(svgNamespace,'svg');
    toolsIcon.setAttribute('viewBox','0 0 20 20');
    toolsIcon.setAttribute('width','17');
    toolsIcon.setAttribute('height','17');
    toolsIcon.setAttribute('fill','none');
    toolsIcon.setAttribute('stroke','currentColor');
    toolsIcon.setAttribute('stroke-width','1.5');
    toolsIcon.setAttribute('stroke-linecap','round');
    const sliders=document.createElementNS(svgNamespace,'path');
    sliders.setAttribute('d','M3.5 6.5h4m3 0h6m-9-2v4M3.5 13.5h6m3 0h4m-4-2v4');
    toolsIcon.append(sliders);
    const tools=button('mobile-composer-tools-toggle','输入工具','composer-toolbar team-mention-menu settings-toggle queued-panel',toolsIcon,()=>{
      const open=!area.classList.contains('mobile-composer-tools-open');
      if(open&&shell.classList.contains('keyboard-open')&&document.activeElement===$('prompt'))document.activeElement.blur?.();
      setMobileComposerToolsOpen(open)
    });
    const hideComposer=button('mobile-composer-collapse','收起输入区','composer-area','⌄',()=>{
      if(setMobileComposerCollapsed(true))restoreComposer.focus({preventScroll:true})
    });
    const restoreComposer=button('mobile-compose-fab','','composer-area','✎',()=>{
      setMobileComposerCollapsed(false);
      $('prompt')?.focus({preventScroll:true})
    });
    head.append(aux,hideHead);
    detail.insertBefore(restoreHead,head);
    form.prepend(tools);
    form.append(hideComposer);
    detail.append(restoreComposer);
    $('photo-picker')?.addEventListener('mousedown',event=>{
      if(mobile.matches&&document.activeElement===$('prompt'))event.preventDefault()
    });
    $('prompt')?.addEventListener('focus',()=>{if(mobile.matches)setMobileComposerCollapsed(false)});
    $('conversation')?.addEventListener('click',event=>{
      if(mobile.matches&&shell.classList.contains('mobile-composer-collapsed')&&event.target.closest?.('.quote-button:not(.copy-button)')){
        setMobileComposerCollapsed(false)
      }
    },true);
    shell.classList.add('mobile-chrome-ready')
  }
  function syncMediaChange(){
    observer?.disconnect();
    if(!wide.matches&&wideToggle){
      wideToggle.hidden=true;
      setWideInfoOpen(false)
    }
    sync()
  }
  mobile.addEventListener?.('change',syncMediaChange);
  wide.addEventListener?.('change',syncMediaChange);
  sync()
}

// The legacy bundle declares draft and the computer epoch below this file.
document.addEventListener('DOMContentLoaded',setupCollapsibleChrome,{once:true});

$('prompt').addEventListener('focus',()=>{if(typeof closeSettings==='function')closeSettings()});

$('prompt').addEventListener('input',()=>{
  if(selected){
    promptDrafts.save(selected,$('prompt').value);
    const current=tasks.find(x=>x.session_id===selected);
    if(current&&current.provider!=='trae')renderClaudeComposer(current,$('send'))
  }else if(draft)promptDrafts.save('new:'+draft.root,$('prompt').value);
  if(typeof updateTeamMentionPopover==='function')updateTeamMentionPopover();
  schedulePromptResize()
});
$('session-ref-picker')?.addEventListener('click',()=>{
  if(typeof openSessionRefPicker==='function')openSessionRefPicker()
});
$('prompt').addEventListener('click',()=>{if(typeof updateTeamMentionPopover==='function')updateTeamMentionPopover()});
$('prompt').addEventListener('keyup',event=>{
  if(['ArrowLeft','ArrowRight','Home','End'].includes(event.key)&&typeof updateTeamMentionPopover==='function'){
    updateTeamMentionPopover()
  }
});

function refreshTeamFlowViewport(){
  const current=selected&&tasks.find(task=>task.session_id===selected);
  if(current?.team?.enabled)renderTeamFlowBar(current)
}

addEventListener('resize',schedulePromptResize);
addEventListener('resize',refreshTeamFlowViewport);
window.visualViewport?.addEventListener('resize',schedulePromptResize);

// Page/address-bar scrolling must not remeasure the composer or reposition
// the fixed shell. Only a focused input needs keyboard pan compensation.
window.visualViewport?.addEventListener('scroll',()=>{if(textEntryFocused())schedulePromptResize()});

document.addEventListener('focusin',schedulePromptResize);
document.addEventListener('focusout',schedulePromptResize);
addEventListener('orientationchange',schedulePromptResize);
addEventListener('orientationchange',refreshTeamFlowViewport);

$('prompt').addEventListener('keydown',event=>{
  if(typeof handleTeamMentionKeydown==='function'&&handleTeamMentionKeydown(event))return;
  if(event.key==='Enter'&&!event.shiftKey&&!event.isComposing){
    event.preventDefault();
    const send=$('send');
    if(send.dataset.mode==='send'&&!send.disabled)$('form').requestSubmit()
  }
});
