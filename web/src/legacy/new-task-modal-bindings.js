// Event wiring of the new task dialog buttons.

$('cancel-new-task').addEventListener('click',()=>{$('new-task-modal').hidden=true});

$('new-task-modal').addEventListener('click',event=>{
  if(event.target===$('new-task-modal'))$('new-task-modal').hidden=true
});

$('create-new-task').addEventListener('click',()=>{
  const projectId=$('project-select').value,folder=chosenFolder();
  if(!projectId||(projectId==='__folder__'&&!folder)){$('new-task-error').textContent='请选择项目或文件夹';return}
  if(folder&&!$('folder-trust-wrap').hidden&&!$('folder-trust').checked){$('new-task-error').textContent='请先确认是否信任这个文件夹';return}
  let preset;
  if(projectId==='__chat__')preset={root:'__chat__',name:'纯聊天',target:{chat:true}};else if(folder){
    const root=folder.path+(folder.newFolder?'/'+folder.newFolder:'');
    preset={root,name:root.split('/').filter(Boolean).pop()||root,target:{folderPath:folder.path,newFolder:folder.newFolder||undefined,trustFolder:$('folder-trust').checked}}
  }else{
    const project=newTaskProjects.find(item=>item.projectId===projectId);
    if(!project){$('new-task-error').textContent='请选择项目或文件夹';return}
    preset={root:project.rootPath,name:project.name||project.rootPath,target:{projectId}}
  }
  $('new-task-modal').hidden=true;
  navigateToDraft({...preset,host:newTaskHost})
});
