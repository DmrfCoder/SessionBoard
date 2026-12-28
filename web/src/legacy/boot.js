// Start-up: instant cache hydration, navigation, prioritized first loads, event stream and periodic reloads.

function hydrateInitialBoardCache(){
  if(typeof isShareGuest==='function'&&isShareGuest())return;
  if(typeof boardSnapshotCache==='undefined'||!boardSnapshotCache||typeof boardSnapshotCache.load!=='function')return;
  const scope=typeof activeComputerScope==='function'?activeComputerScope():'';
  const cached=boardSnapshotCache.load(scope);
  if(!cached||!Array.isArray(cached.tasks)||!cached.tasks.length)return;
  tasks=typeof applyPendingArchiveOverrides==='function'
    ?applyPendingArchiveOverrides(cached.tasks,{authoritative:false})
    :cached.tasks;
  if(typeof tasksHydratedFromCache==='boolean')tasksHydratedFromCache=true;
  if(typeof hydratedSelectedId!=='undefined')hydratedSelectedId=cached.selected||null;
  if(cached.installedHosts&&typeof setInstalledHosts==='function')setInstalledHosts(cached.installedHosts);
  const totalEl=$('total'),runEl=$('running');
  const ordinary=tasks.filter(task=>task.is_repo_integrator!==true);
  if(totalEl)totalEl.textContent=String(ordinary.length);
  if(runEl)runEl.textContent=String(ordinary.filter(x=>!x.board_archived&&(
    typeof isRunningListTask==='function'?isRunningListTask(x)
      :x.status==='running'||x.status==='launching'||x.is_draft_creating
  )).length);
}

$('approve').addEventListener('click',()=>decide('accept'));
$('decline').addEventListener('click',()=>decide('decline'));
addEventListener('popstate',handlePopState);
let secondaryLoaded=false;
const loadSecondaryBoot=()=>{
  if(secondaryLoaded)return;
  secondaryLoaded=true;
  loadModels();
  if(typeof loadTeamCatalog==='function'&&!(typeof isShareGuest==='function'&&isShareGuest()))loadTeamCatalog();
  loadUsageLimits();
  loadAidenUsage();
  loadClaudeUsage();
  loadAntigravityUsage()
};
const isGuestBoot=typeof isShareGuest==='function'&&isShareGuest();
const hasRemotePeerBoot=!isGuestBoot&&typeof hasRemoteUrlPeer==='function'&&hasRemoteUrlPeer();
if(hasRemotePeerBoot){
  if(typeof hydrateOpenDrafts==='function')hydrateOpenDrafts();
  if(typeof renderDraftDock==='function')renderDraftDock();
  Promise.resolve(initNavigation()).then(res=>{
    if(res?.switched||res?.status==='stale')return;
    if(res?.status==='matched'||res?.status==='offline'){
      schedulePoll();
      connectEvents();
      setTimeout(loadSecondaryBoot,160);
      return;
    }
    hydrateInitialBoardCache();
    const fallbackId=typeof defaultLocalInitialSelection==='function'?defaultLocalInitialSelection():null;
    if(fallbackId&&!selected&&!draft)select(fallbackId,true,{explicitView:false});
    else if(!selected&&!draft)select(null,false);
    const initialRefreshJob=Promise.resolve(refresh());
    schedulePoll();
    connectEvents();
    initialRefreshJob.finally(loadSecondaryBoot);
    setTimeout(loadSecondaryBoot,160);
  });
}else{
  hydrateInitialBoardCache();
  if(typeof hydrateOpenDrafts==='function')hydrateOpenDrafts();
  if(typeof renderDraftDock==='function')renderDraftDock();
  if(!isGuestBoot)initNavigation();
  const initialRefreshJob=Promise.resolve(refresh());
  schedulePoll();
  connectEvents();
  initialRefreshJob.finally(loadSecondaryBoot);
  setTimeout(loadSecondaryBoot,160);
}
setInterval(loadClaudeUsage,60000);
setInterval(loadAntigravityUsage,60000);
setInterval(loadModels,300000);
setInterval(loadUsageLimits,60000);
setInterval(loadAidenUsage,60000);
