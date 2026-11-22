// Rendering the conversation, from the cache or the board, and marking sessions read.

function applyCachedConversation(id,entry){
  if(!entry||selected!==id||shownRevision>=0)return false;
  serverMessages=entry.messages;
  shownRevision=entry.revision;
  shownStamp=entry.stamp||null;
  renderConversation();
  return true
}

async function showCachedConversation(id){
  const generation=selectionGeneration;
  if(applyCachedConversation(id,messageCache.peek(id)))return;
  messages.replaceChildren(empty('正在读取对话…'));
  const entry=await Promise.race([messageCache.load(id),new Promise(resolve=>setTimeout(()=>resolve(null),400))]);
  if(generation===selectionGeneration)applyCachedConversation(id,entry)
}

function renderConversation(){
  if(!selected)return;
  const provider=selectedProvider();
  if(provider&&messageNodes.labelProvider!==provider){messageNodes.clear();messageNodes.labelProvider=provider}
  conversationScroller.beforeRender();
  messages.className='conversation-inner';
  const groups=[];
  for(const [index,item] of serverMessages.entries()){
    const process=item.role==='assistant'&&item.phase!=='final_answer',replySource=process?((item.reply_source==='cli'||item.via_cli)?'cli':'app'):null,last=groups.at(-1);
    if(process&&last?.process&&last.replySource===replySource)last.items.push(item);
    else groups.push({key:'server-'+index,start:index,process,replySource,items:[item]});
  }
  // A canceled follow-up stays where it was sent; ones still on their way stay last.
  for(const item of optimisticItems(selected)){
    const group={key:'pending-'+item.requestId,optimistic:item};
    if(item.state!=='canceled'){groups.push(group);continue}
    const at=groups.findIndex(other=>other.start!==undefined&&other.start>=item.baselineCount);
    groups.splice(at<0?groups.length:at,0,group)
  }
  const nodes=[],keep=new Set();
  for(const group of groups){
    keep.add(group.key);
    const signatures=(group.items||[group.optimistic]).map(item=>JSON.stringify(item,(key,value)=>key==='file'?undefined:value));
    let cached=messageNodes.get(group.key);
    if(cached&&JSON.stringify(cached.signatures)===JSON.stringify(signatures)){nodes.push(cached.node);continue}
    if(cached&&group.process&&cached.signatures.length<=signatures.length&&cached.signatures.every((sig,index)=>sig===signatures[index])){
      const entries=cached.node.querySelector('.process-list');
      for(const [offset,item] of group.items.slice(cached.signatures.length).entries())entries.append(processEntry(item,group.key+'-'+(cached.signatures.length+offset)));
      cached.signatures=signatures;
    }else{
      const open=cached?.node.querySelector('.process-details')?.open;
      const node=group.optimistic?optimisticNode(group.optimistic):messageNode(group.items[0],group.key);
      if(group.process){
        for(const [offset,item] of group.items.slice(1).entries())node.querySelector('.process-list').append(processEntry(item,group.key+'-'+(offset+1)));
        if(open!==undefined)node.querySelector('.process-details').open=open
      }
      node.dataset.scrollKey=group.key;
      cached={node,signatures};
      messageNodes.set(group.key,cached);
    }
    nodes.push(cached.node);
  }
  if(!nodes.length)nodes.push(empty(uiText('conversation.empty','还没有可显示的文字消息。')));
  // Retain existing nodes and loaded images; only insert/remove changed groups.
  let cursor=messages.firstChild;
  for(const node of nodes){
    if(node===cursor)cursor=cursor.nextSibling;else messages.insertBefore(node,cursor)
  }
  while(cursor){const next=cursor.nextSibling;cursor.remove();cursor=next}
  for(const key of messageNodes.keys())if(!keep.has(key))messageNodes.delete(key);
  conversationScroller.afterRender();
  if(typeof applyChatSearch==='function')applyChatSearch({preserveIndex:true,scroll:false});
}

async function markRead(id){
  try{
    const response=await fetch('/api/sessions/'+id+'/read',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    if(!response.ok)return;
    const task=tasks.find(x=>x.session_id===id);
    if(task){task.unread=false;renderList()}
  }catch(e){}
}
