// Event wiring of the task list.

list.addEventListener('scroll',()=>{
  if(typeof closeSwipeRow==='function')closeSwipeRow();
  if(!isListVisible()||restoringListScroll)return;
  if(listScrollFrame&&list.scrollTop===0&&savedListScrollTop>0)return;
  cancelAnimationFrame(listScrollFrame);
  listScrollFrame=0;
  savedListScrollTop=list.scrollTop
},{passive:true});
