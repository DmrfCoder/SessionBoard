// Bindings between sidebar/topbar entry buttons and Tatai.{settings,health,onboarding} (M4-1/2/3).

(function initConsoleBindings(){
  if(typeof Tatai==='undefined')return;
  const isRelay=Boolean(Tatai.shell||Tatai.relay?.mode==='relay'||Tatai.net?.isRelay);
  const isRemoteView=()=>Boolean(isRelay||Tatai.computers?.isActiveRemote?.());

  function updateHealthIndicator(summary){
    const dot=typeof $==='function'?$('health-status-dot'):null;
    const labelEl=typeof $==='function'?$('health-status-label'):null;
    const badge=typeof $==='function'?$('health-issue-badge'):null;
    const btn=typeof $==='function'?$('open-health'):null;
    const remote=Boolean(summary?.remote||isRemoteView());
    if(remote){
      if(dot){
        dot.classList.remove('is-warn','is-error');
        dot.classList.add('is-ok');
      }
      if(labelEl)labelEl.textContent='就绪';
      if(badge){
        badge.hidden=true;
        badge.textContent='0';
        badge.classList.remove('is-warn');
      }
      if(btn)btn.hidden=true;
      return;
    }
    if(btn)btn.hidden=false;
    if(!summary)return;
    const status=summary.overall_status||'ok';
    const issues=Number(summary.issue_count)||0;
    const isReady=status==='ok'&&issues<=0;
    if(dot){
      dot.classList.remove('is-ok','is-warn','is-error');
      dot.classList.add(status==='error'?'is-error':status==='warn'?'is-warn':'is-ok');
    }
    if(labelEl){
      labelEl.textContent=isReady?'就绪':'健康状态';
    }
    if(badge){
      badge.hidden=issues<=0;
      badge.textContent=issues>99?'99+':String(issues);
      badge.classList.toggle('is-warn',status==='warn');
    }
    if(btn){
      btn.title=issues>0?'健康状态：发现 '+issues+' 项待处理问题，点击查看并一键修复':'系统已就绪（点击查看各端状态）';
    }
  }

  function updatePairingBadge(count){
    const badge=typeof $==='function'?$('settings-pairing-badge'):null;
    if(!badge)return;
    const n=Number(count)||0;
    badge.hidden=n<=0;
    badge.textContent=n>9?'9+':String(n);
  }

  const consoleNavEl=typeof $==='function'?$('console-nav'):null;
  const openSettingsBtn=typeof $==='function'?$('open-settings'):null;
  const openHealthBtn=typeof $==='function'?$('open-health'):null;
  let consolePollTimer=0;

  function syncConsoleVisibility(caps){
    const supported=caps?caps.console===true:(Tatai.capabilities?.supportsConsole?.()??true);
    if(consoleNavEl)consoleNavEl.hidden=!supported;
    if(openSettingsBtn)openSettingsBtn.hidden=!supported;
    if(openHealthBtn&&isRemoteView()){
      updateHealthIndicator({remote:true});
    }else if(openHealthBtn){
      openHealthBtn.hidden=false;
    }
    if(caps&&caps.console===false&&consolePollTimer&&typeof clearInterval==='function'){
      clearInterval(consolePollTimer);
      consolePollTimer=0
    }
  }

  Tatai.capabilities?.subscribe?.(caps=>{
    syncConsoleVisibility(caps);
    if(typeof showTask==='function'&&typeof selected!=='undefined')showTask();
    if(typeof listSignature!=='undefined')listSignature='';
    if(typeof renderList==='function')renderList()
  });
  syncConsoleVisibility();

  async function pollPendingPairings(){
    if(Tatai.capabilities&&Tatai.capabilities.get().console!==true)return;
    try{
      const res=await Tatai.net.request('/api/remote/pairing/requests',{method:'GET',cache:'no-store'});
      if(res.status===404||res.status===405||res.status===501)return;
      if(!res.ok)return;
      const data=await res.json();
      updatePairingBadge(Array.isArray(data?.requests)?data.requests.length:0);
    }catch{}
  }

  Tatai.extensionPanels?.bindBoard({
    button: document.getElementById('open-extension-panels'),
    computers: Tatai.computers,
  });
  if (Tatai.extensionPanels) {
    document.addEventListener('tower-extension-panels-change', () => {
      const key = archiveBindingKey(selected, tasks.find(task => task.session_id === selected));
      renderDetailArchiveBinding(key ? archiveBindingBySession.get(key)?.binding : null);
    });
  }
  Tatai.capabilitySync?.bindBoard({
    button: document.getElementById('open-capability-sync'),
    badge: document.getElementById('capability-sync-badge'),
    computers: Tatai.computers,
  });

  Tatai.schedules?.bindBoard({
    computers: Tatai.computers,
    isGuest: ()=>Tatai.shareGuest?.active,
    sessions: ()=>typeof tasks!=='undefined'?tasks:[],
    sessionTitle: task=>typeof cleanTaskTitle==='function'?cleanTaskTitle(task):task.title,
    openSession: id=>{if(typeof navigateToTask==='function')navigateToTask(id)},
  });

  openSettingsBtn?.addEventListener('click',()=>{
    Tatai.settings?.open();
  });

  openHealthBtn?.addEventListener('click',()=>{
    Tatai.health?.open({probe:true,refresh:true});
  });

  Tatai.settings?.bindHooks?.({
    onQuickLinksSaved(prefs){
      Tatai.quickLinks?.update(prefs);
    },
    onPermissionsSaved(){
      Tatai.approvals?.loadPermissions?.({force:true});
      if(typeof showTask==='function')showTask();
    },
    onHealthChanged(snapshot){
      updateHealthIndicator(snapshot);
    },
    onPairingCountChanged(count){
      updatePairingBadge(count);
    },
    onDataCleared(){
      if(typeof selected!=='undefined'&&selected&&typeof select==='function')select(null);
      if(typeof refresh==='function')refresh();
    },
    onOpenOnboarding(){
      Tatai.onboarding?.open?.({startStep:1});
    },
  });

  Tatai.health?.bindHooks?.({
    onOpenSettings(tabId){
      Tatai.settings?.open?.(tabId);
    },
    onSummaryChange(summary){
      updateHealthIndicator(summary);
    },
  });

  Tatai.onboarding?.bindHooks?.({
    onPermissionsSaved(){
      Tatai.approvals?.loadPermissions?.({force:true});
      if(typeof showTask==='function')showTask();
    },
    onOpenNewTask(){
      if(typeof openNewTask==='function')openNewTask();
    },
    onComplete(){
      Tatai.health?.refreshSummary?.();
      if(typeof refresh==='function')refresh();
    },
  });

  if(!isRelay){
    Promise.resolve(Tatai.health?.refreshSummary?.()).then(summary=>{
      syncConsoleVisibility();
      if(Tatai.capabilities&&Tatai.capabilities.get().console!==true)return;
      pollPendingPairings();
      Tatai.onboarding?.maybeAutoOpen?.();
      if(typeof setInterval==='function'&&!consolePollTimer){
        consolePollTimer=setInterval(()=>{
          if(Tatai.capabilities&&Tatai.capabilities.get().console===false){
            clearInterval(consolePollTimer);
            consolePollTimer=0;
            return;
          }
          Tatai.health?.refreshSummary?.();
          pollPendingPairings();
          Tatai.capabilitySync?.refreshBadge();
        },30000);
      }
    });
  }else{
    syncConsoleVisibility({console:true});
    updateHealthIndicator({remote:true});
  }
})();
