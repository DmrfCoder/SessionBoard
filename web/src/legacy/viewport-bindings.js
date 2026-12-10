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
  const passed=acceptance?.querySelector('.team-acceptance-count.is-pass')?.textContent.match(/\d+\/\d+/)?.[0];
  const fuse=mobileChromeVisible('team-gate-ruling-bar')||flow?.querySelector('.gate-fuse_warning');
  const flowTone=flow?.dataset.tone;
  const flowLabel=fuse?'熔断':({running:'编排中',paused:'编排暂停',failed:'编排异常'})[flowTone]||'编排';
  const summary=[flow||fuse?flowLabel:'',acceptance?'验收'+(passed?' '+passed:''):''].filter(Boolean).join(' · ')
    ||(collapsibleWorktree?(worktreeBlocked?'隔离受阻':'隔离'):'');
  const tone=fuse?'failed':flowTone||(worktreeBlocked?'paused':'');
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

function setupCollapsibleChrome(){
  if(typeof document==='undefined'||typeof document.createElement!=='function'||typeof matchMedia!=='function')return;
  const shell=$('shell'),head=$('detail-head'),area=$('composer-area'),form=$('form');
  const detail=head?.parentElement;
  if(!shell||!detail||!area||!form||$('mobile-aux-toggle'))return;
  const mobile=matchMedia('(max-width:760px)');
  const tablet=matchMedia('(min-width:761px) and (any-pointer:coarse), (min-width:761px) and (hover:none)');
  let observer,tabletToggle,tabletSessionKey;

  function setTabletWorktreeOpen(open){
    shell.classList.toggle('tablet-worktree-open',open);
    tabletToggle.setAttribute('aria-expanded',String(open))
  }

  function syncTablet(sessionKey,collapsibleWorktree,worktreeBlocked){
    if(!tabletToggle){
      tabletToggle=button('tablet-worktree-toggle','','worktree-detail','⌄',()=>{
        setTabletWorktreeOpen(!shell.classList.contains('tablet-worktree-open'))
      },'pill-toggle tablet-only-ctrl');
      (head.querySelector('.detail-actions')||head).prepend(tabletToggle);
      shell.classList.add('tablet-chrome-ready')
    }
    tabletToggle.hidden=!collapsibleWorktree;
    if(tabletToggle.hidden||sessionKey!==tabletSessionKey)setTabletWorktreeOpen(false);
    tabletSessionKey=sessionKey;
    if(collapsibleWorktree)updateMobileChromeButton(tabletToggle,worktreeBlocked?'隔离受阻':'隔离',worktreeBlocked?'paused':'')
  }

  function sync(){
    if(!mobile.matches&&!tablet.matches)return;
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
    if(tablet.matches)syncTablet(sessionKey,collapsibleWorktree,worktreeBlocked);
    if(typeof MutationObserver!=='function')return;
    observer??=new MutationObserver(records=>{
      if(records.every(record=>record.target.closest?.('.mobile-only-ctrl,.tablet-only-ctrl')))return;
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
      if(tablet.matches)attributeFilter.push('class');
      observer.observe(worktree,{childList:true,subtree:true,attributes:true,attributeFilter})
    }
    if(mobile.matches){
      observer.observe(area,{subtree:true,childList:true,characterData:true,attributes:true,attributeFilter:['hidden','class']});
      const flow=$('team-flow-bar'),acceptance=$('team-acceptance-bar');
      if(flow)observer.observe(flow,{attributes:true,attributeFilter:['hidden','data-tone']});
      if(acceptance)observer.observe(acceptance,{childList:true,attributes:true,attributeFilter:['hidden']})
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
    const aux=button('mobile-aux-toggle','','detail-context-usage team-flow-bar team-acceptance-bar worktree-detail','⌄',()=>{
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
    if(!tablet.matches&&tabletToggle){
      tabletToggle.hidden=true;
      setTabletWorktreeOpen(false)
    }
    sync()
  }
  mobile.addEventListener?.('change',syncMediaChange);
  tablet.addEventListener?.('change',syncMediaChange);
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
