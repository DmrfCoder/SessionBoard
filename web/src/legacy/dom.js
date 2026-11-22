// Element lookup, the main containers and small DOM helpers.

const $=id=>document.getElementById(id), list=$('list'), messages=$('messages'), conversation=$('conversation');

function empty(text){
  const div=document.createElement('div');
  div.className='detail-empty';
  div.textContent=text;
  return div
}

// Copy a message's own text. The clipboard API needs a secure page; plain-http links fall back to a hidden textarea.
async function copyText(text){
  try{
    if(navigator.clipboard&&window.isSecureContext){await navigator.clipboard.writeText(text);return true}
  }catch(e){}
  const area=document.createElement('textarea');
  area.value=text;
  area.setAttribute('readonly','');
  area.style.cssText='position:fixed;top:0;left:-9999px;opacity:0';
  document.body.append(area);
  area.select();
  area.setSelectionRange(0,text.length);
  let ok=false;
  try{ok=document.execCommand('copy')}catch(e){}
  area.remove();
  return ok
}
