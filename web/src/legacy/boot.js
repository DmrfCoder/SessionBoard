// Start-up: navigation, first loads, the event stream and periodic reloads.

$('approve').addEventListener('click',()=>decide('accept'));
$('decline').addEventListener('click',()=>decide('decline'));
$('mobile-back').addEventListener('click',typeof exitMobileBoard==='function'?exitMobileBoard:navigateBackToList);
addEventListener('popstate',handlePopState);
if(!(typeof isShareGuest==='function'&&isShareGuest()))initNavigation();
refresh();
schedulePoll();
connectEvents();
loadModels();
if(typeof loadTeamCatalog==='function'&&!(typeof isShareGuest==='function'&&isShareGuest()))loadTeamCatalog();
loadUsageLimits();
loadClaudeUsage();
loadAntigravityUsage();
setInterval(loadClaudeUsage,60000);
setInterval(loadAntigravityUsage,60000);
setInterval(loadModels,300000);
setInterval(loadUsageLimits,60000);
