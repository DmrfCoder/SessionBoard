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
  if(runEl)runEl.textContent=String(ordinary.filter(x=>x.status==='running').length);
}

$('approve').addEventListener('click',()=>decide('accept'));
$('decline').addEventListener('click',()=>decide('decline'));
addEventListener('popstate',handlePopState);
hydrateInitialBoardCache();
if(typeof hydrateOpenDrafts==='function')hydrateOpenDrafts();
if(typeof renderDraftDock==='function')renderDraftDock();
if(!(typeof isShareGuest==='function'&&isShareGuest()))initNavigation();
const initialRefreshJob=Promise.resolve(refresh());
schedulePoll();
connectEvents();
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
initialRefreshJob.finally(loadSecondaryBoot);
setTimeout(loadSecondaryBoot,160);
setInterval(loadClaudeUsage,60000);
setInterval(loadAntigravityUsage,60000);
setInterval(loadModels,300000);
setInterval(loadUsageLimits,60000);
setInterval(loadAidenUsage,60000);
