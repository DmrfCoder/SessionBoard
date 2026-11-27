// Start-up: navigation, first loads, the event stream and periodic reloads.

$('approve').addEventListener('click',()=>decide('accept'));
$('decline').addEventListener('click',()=>decide('decline'));
$('mobile-back').addEventListener('click',navigateBackToList);
addEventListener('popstate',handlePopState);
initNavigation();
refresh();
schedulePoll();
connectEvents();
loadModels();
if(typeof loadTeamCatalog==='function')loadTeamCatalog();
loadUsageLimits();
loadClaudeUsage();
loadAntigravityUsage();
setInterval(loadClaudeUsage,60000);
setInterval(loadAntigravityUsage,60000);
setInterval(loadModels,300000);
setInterval(loadUsageLimits,60000);
