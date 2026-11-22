// State and event wiring of the new task dialog and the brand icon.

let newTaskHost='codex',newTaskRoot='',newTaskProjects=[];

for(const button of document.querySelectorAll('.host-choice button'))button.addEventListener('click',()=>{
  if(newTaskHost===button.dataset.host)return;
  newTaskHost=button.dataset.host;
  renderHostChoice();
  loadNewTaskProjects()
});

let folderView=null;

$('project-select').addEventListener('change',()=>{
  const picking=$('project-select').value==='__folder__';
  $('folder-picker').hidden=!picking;
  if(picking&&!folderView)openFolder();
  renderFolderTrust()
});

$('folder-up').addEventListener('click',()=>{if(folderView?.parent)openFolder(folderView.parent)});
$('folder-new-name').addEventListener('input',renderFolderTrust);

// New session in a project: a blank conversation whose composer sends the first message (text and images).
let draft=null;

document.querySelector('.brand-icon').replaceChildren(hostIcon('claude'));
$('new-task').addEventListener('click',()=>openNewTask());
