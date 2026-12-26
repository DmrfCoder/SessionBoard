// Event wiring of the new task dialog buttons.

let newTaskWorktree=null,folderRequest=0;

function closeNewTaskPicker(){
  $('new-task-modal').hidden=true;
  folderRequest++;
  if(typeof disposeWorktreeChoice==='function')disposeWorktreeChoice(newTaskWorktree);
  newTaskWorktree=null;
  if(typeof newTaskTopicMeta!=='undefined')newTaskTopicMeta=null
}

$('cancel-new-task').addEventListener('click',closeNewTaskPicker);

$('new-task-modal').addEventListener('click',event=>{
  if(event.target===$('new-task-modal'))closeNewTaskPicker()
});

$('create-new-task').addEventListener('click',()=>{
  if(newTaskHost==='trae')return;
  const projectId=$('project-select').value,folder=chosenFolder();
  if(!projectId||(projectId==='__folder__'&&!folder)){$('new-task-error').textContent='请选择项目或文件夹';return}
  let preset;
  if(projectId==='__chat__')preset={root:'__chat__',name:'纯聊天',target:{chat:true}};else if(folder){
    const root=folder.path+(folder.newFolder?'/'+folder.newFolder:'');
    preset={root,name:root.split('/').filter(Boolean).pop()||root,target:{folderPath:folder.path,newFolder:folder.newFolder||undefined}}
  }else{
    const project=newTaskProjects.find(item=>item.projectId===projectId);
    if(!project){$('new-task-error').textContent='请选择项目或文件夹';return}
    preset={root:project.rootPath,name:project.name||project.rootPath,target:{projectId}}
  }
  const worktree=newTaskWorktree;
  newTaskWorktree=null;
  const topicMeta=typeof newTaskTopicMeta!=='undefined'&&newTaskTopicMeta?{...newTaskTopicMeta}:null;
  closeNewTaskPicker();
  navigateToDraft({...preset,host:newTaskHost,worktree,topicMeta})
});
