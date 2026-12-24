// In-conversation keyword search (highlight + prev/next jump + auto-unfold) and keyboard guards.

let chatSearchOpen=false,chatSearchQuery='',chatSearchHits=[],chatSearchIndex=-1;

const CHAT_SEARCH_SKIP_TAGS=new Set(['BUTTON','SCRIPT','STYLE','MARK','SVG','INPUT','TEXTAREA','SELECT']);
const CHAT_SEARCH_SKIP_CLASSES=['message-head','code-block-bar','fold-toggle','process-summary','process-actions','quote-button','copy-button'];

function isEditableTarget(target){
  if(!target)return false;
  const tag=String(target.tagName||'').toUpperCase();
  if(tag==='INPUT'||tag==='TEXTAREA'||tag==='SELECT')return true;
  if(target.isContentEditable)return true;
  if(typeof target.closest==='function'&&target.closest('[contenteditable="true"],[contenteditable=""]'))return true;
  return false
}

function anyModalOpen(){
  for(const id of ['new-task-modal','file-preview-modal','lightbox']){
    const el=typeof $==='function'?$(id):null;
    if(el&&!el.hidden)return true
  }
  return false
}

function isChatSearchSkipped(node){
  if(!node||node.nodeType===3)return false;
  const tag=String(node.tagName||'').toUpperCase();
  if(CHAT_SEARCH_SKIP_TAGS.has(tag))return true;
  if(node.hidden&&!node.classList?.contains('tool-steps-extra'))return true;
  const cls=String(node.className||'').split(/\s+/);
  for(const skip of CHAT_SEARCH_SKIP_CLASSES)if(cls.includes(skip))return true;
  return false
}

function mergeAdjacentTextNodes(parent){
  if(!parent)return;
  if(typeof parent.normalize==='function'){parent.normalize();return}
  const kids=parent.childNodes||parent.children;
  if(!Array.isArray(kids))return;
  for(let i=kids.length-1;i>0;i--){
    if(kids[i]?.nodeType===3&&kids[i-1]?.nodeType===3){
      kids[i-1].textContent=(kids[i-1].textContent||'')+(kids[i].textContent||'');
      if(typeof kids[i].remove==='function')kids[i].remove();
      else kids.splice(i,1)
    }
  }
}

function clearChatSearchHighlights(root){
  const container=root||(typeof messages!=='undefined'?messages:null);
  if(!container||typeof container.querySelectorAll!=='function')return;
  const marks=[...container.querySelectorAll('mark.chat-search-hit')];
  const touched=new Set();
  for(const mark of marks){
    const parent=mark.parentNode;
    if(!parent)continue;
    const textNode=document.createTextNode(mark.textContent||'');
    if(typeof parent.insertBefore==='function')parent.insertBefore(textNode,mark);
    if(typeof mark.remove==='function')mark.remove();
    else if(typeof parent.removeChild==='function')parent.removeChild(mark);
    touched.add(parent)
  }
  for(const parent of touched)mergeAdjacentTextNodes(parent)
}

function collectSearchTextNodes(root,out=[]){
  if(!root)return out;
  const kids=root.childNodes||root.children||[];
  for(const child of [...kids]){
    if(!child)continue;
    if(child.nodeType===3){
      if(child.textContent)out.push(child)
    }else if(!isChatSearchSkipped(child)){
      collectSearchTextNodes(child,out)
    }
  }
  return out
}

function revealSearchHit(mark){
  let cur=mark?.parentNode;
  const stop=typeof messages!=='undefined'?messages:null;
  while(cur&&cur!==stop){
    if(String(cur.tagName||'').toUpperCase()==='DETAILS'&&!cur.open)cur.open=true;
    if(cur.classList?.contains('tool-steps-extra')&&cur.hidden){
      cur.hidden=false;
      const wrap=cur.parentNode;
      wrap?.classList?.remove('is-collapsed');
      const btn=wrap?.querySelector?.('.tool-fold-toggle');
      if(btn){
        btn.setAttribute('aria-expanded','true');
        btn.textContent=uiText('tools.collapseLess','收起工具调用')
      }
    }
    if(cur.classList?.contains('is-collapsed')){
      cur.classList.remove('is-collapsed');
      const codeBtn=cur.querySelector?.('.code-fold-toggle');
      if(codeBtn){
        codeBtn.setAttribute('aria-expanded','true');
        codeBtn.textContent=uiText('codeBlock.collapseLines','收起');
        if(codeBtn.dataset?.foldKey&&typeof writeFoldExpanded==='function')writeFoldExpanded(codeBtn.dataset.foldKey,true)
      }
      const siblingBtn=cur.parentNode?.querySelector?.('.output-fold-toggle');
      if(siblingBtn){
        siblingBtn.setAttribute('aria-expanded','true');
        siblingBtn.textContent=uiText('longOutput.collapseLines','收起');
        if(siblingBtn.dataset?.foldKey&&typeof writeFoldExpanded==='function')writeFoldExpanded(siblingBtn.dataset.foldKey,true)
      }
    }
    cur=cur.parentNode
  }
}

function updateChatSearchBarUI(){
  const countEl=typeof $==='function'?$('chat-search-count'):null;
  const prevBtn=typeof $==='function'?$('chat-search-prev'):null;
  const nextBtn=typeof $==='function'?$('chat-search-next'):null;
  const query=chatSearchQuery.trim();
  const total=chatSearchHits.length;
  if(countEl){
    if(!query)countEl.textContent='';
    else if(!total)countEl.textContent=uiText('conversation.searchNoMatch','无匹配（0 / 0）');
    else countEl.textContent=uiText('conversation.searchCount','当前第 {current} / {total} 处',{current:chatSearchIndex+1,total})
  }
  if(countEl&&chatSearchOpen&&query&&typeof hasOlderMessages!=='undefined'&&hasOlderMessages){
    const loading=typeof loadingOlderMessages!=='undefined'&&loadingOlderMessages;
    const hint=loading?'正在加载历史…':'仅搜索已加载消息；点击加载全部历史';
    if(typeof countEl.append==='function'&&typeof document!=='undefined'&&typeof document.createElement==='function'){
      const button=document.createElement('button');
      button.type='button';
      button.className='chat-search-load-older';
      button.textContent=hint;
      button.disabled=!!loading;
      button.addEventListener('click',async()=>{
        if(typeof loadOlderMessages!=='function')return;
        const id=typeof selected!=='undefined'?selected:null;
        const generation=typeof selectionGeneration!=='undefined'?selectionGeneration:null;
        const hadHits=chatSearchHits.length>0;
        button.disabled=true;
        try{
          await loadOlderMessages({all:true});
        }catch(e){
          button.textContent='历史加载失败，点击重试';
          return
        }finally{button.disabled=false}
        if((typeof selected==='undefined'||selected===id)&&
          (typeof selectionGeneration==='undefined'||selectionGeneration===generation)&&chatSearchOpen)
          applyChatSearch({preserveIndex:hadHits,scroll:!hadHits});
      });
      countEl.append(button);
    }else countEl.textContent+=' · '+hint;
  }
  if(prevBtn)prevBtn.disabled=total<=0;
  if(nextBtn)nextBtn.disabled=total<=0
}

function setActiveChatSearchHit(nextIndex,scroll=true){
  const total=chatSearchHits.length;
  if(!total){
    chatSearchIndex=-1;
    updateChatSearchBarUI();
    return null
  }
  if(chatSearchIndex>=0&&chatSearchHits[chatSearchIndex]){
    chatSearchHits[chatSearchIndex].classList?.remove('is-active');
    chatSearchHits[chatSearchIndex].removeAttribute?.('aria-current')
  }
  chatSearchIndex=((nextIndex%total)+total)%total;
  const hit=chatSearchHits[chatSearchIndex];
  hit.classList?.add('is-active');
  hit.setAttribute?.('aria-current','true');
  if(scroll&&typeof conversationScroller!=='undefined')conversationScroller?.detach?.();
  revealSearchHit(hit);
  if(scroll&&typeof hit.scrollIntoView==='function')hit.scrollIntoView({block:'center',behavior:'smooth'});
  updateChatSearchBarUI();
  return hit
}

function applyChatSearch(options={}){
  const container=options.container||(typeof messages!=='undefined'?messages:null);
  clearChatSearchHighlights(container);
  chatSearchHits=[];
  const query=chatSearchQuery.trim();
  if(!chatSearchOpen||!query||!container){
    chatSearchIndex=-1;
    updateChatSearchBarUI();
    return 0
  }
  const needle=query.toLowerCase();
  const textNodes=collectSearchTextNodes(container);
  for(const textNode of textNodes){
    const raw=String(textNode.textContent||'');
    const lower=raw.toLowerCase();
    let from=0,pos=lower.indexOf(needle,from);
    if(pos<0)continue;
    const parent=textNode.parentNode;
    if(!parent||typeof parent.insertBefore!=='function')continue;
    while(pos>=0){
      if(pos>from)parent.insertBefore(document.createTextNode(raw.slice(from,pos)),textNode);
      const mark=document.createElement('mark');
      mark.className='chat-search-hit';
      mark.textContent=raw.slice(pos,pos+needle.length);
      parent.insertBefore(mark,textNode);
      chatSearchHits.push(mark);
      from=pos+needle.length;
      pos=lower.indexOf(needle,from)
    }
    if(from<raw.length)parent.insertBefore(document.createTextNode(raw.slice(from)),textNode);
    if(typeof textNode.remove==='function')textNode.remove();
    else if(typeof parent.removeChild==='function')parent.removeChild(textNode)
  }
  if(!chatSearchHits.length){
    chatSearchIndex=-1;
    updateChatSearchBarUI();
    return 0
  }
  const targetIdx=options.preserveIndex&&chatSearchIndex>=0&&chatSearchIndex<chatSearchHits.length?chatSearchIndex:0;
  setActiveChatSearchHit(targetIdx,options.scroll!==false);
  return chatSearchHits.length
}

function setChatSearchQuery(query,options={}){
  chatSearchQuery=String(query||'');
  return applyChatSearch(options)
}

function stepChatSearch(delta){
  if(!chatSearchHits.length)return null;
  const start=chatSearchIndex<0?0:chatSearchIndex+delta;
  return setActiveChatSearchHit(start,true)
}

function openChatSearch(focus=true){
  if(typeof selected==='undefined'||!selected)return;
  chatSearchOpen=true;
  const bar=typeof $==='function'?$('chat-search-bar'):null;
  const toggle=typeof $==='function'?$('chat-search-toggle'):null;
  const input=typeof $==='function'?$('chat-search-input'):null;
  if(bar)bar.hidden=false;
  if(toggle)toggle.setAttribute('aria-expanded','true');
  if(input&&chatSearchQuery&&input.value!==chatSearchQuery)input.value=chatSearchQuery;
  if(chatSearchQuery.trim())applyChatSearch({preserveIndex:true,scroll:true});
  else updateChatSearchBarUI();
  if(focus&&input){
    input.focus?.();
    input.select?.()
  }
}

function closeChatSearch(restoreFocus=false){
  chatSearchOpen=false;
  clearChatSearchHighlights();
  chatSearchHits=[];
  chatSearchIndex=-1;
  const bar=typeof $==='function'?$('chat-search-bar'):null;
  const toggle=typeof $==='function'?$('chat-search-toggle'):null;
  if(bar)bar.hidden=true;
  if(toggle){
    toggle.setAttribute('aria-expanded','false');
    if(restoreFocus)toggle.focus?.()
  }
  updateChatSearchBarUI()
}

function resetChatSearchForSession(nextId){
  clearChatSearchHighlights();
  chatSearchHits=[];
  chatSearchIndex=-1;
  if(!nextId){
    chatSearchOpen=false;
    chatSearchQuery='';
    const bar=typeof $==='function'?$('chat-search-bar'):null;
    const toggle=typeof $==='function'?$('chat-search-toggle'):null;
    const input=typeof $==='function'?$('chat-search-input'):null;
    if(bar)bar.hidden=true;
    if(toggle)toggle.setAttribute('aria-expanded','false');
    if(input)input.value=''
  }
  updateChatSearchBarUI()
}
