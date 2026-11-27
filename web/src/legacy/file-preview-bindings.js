// Event wiring of the in-web file preview modal.

$('file-preview-modal')?.addEventListener('click',event=>{if(event.target===$('file-preview-modal'))closeFilePreview()});
$('file-preview-close')?.addEventListener('click',event=>{event.stopPropagation();closeFilePreview()});
$('file-preview-back')?.addEventListener('click',event=>{event.stopPropagation();filePreviewBack()});
$('file-preview-download')?.addEventListener('click',event=>{
  const dl=event.currentTarget;
  if(dl?.dataset?.relayDownload){
    event.preventDefault();
    event.stopPropagation();
    triggerPreviewDownload(dl.dataset.relayDownload,dl.dataset.relayDownloadName);
  }
});
$('file-preview-copy-content')?.addEventListener('click',event=>{
  event.stopPropagation();
  copyPreviewContent();
});
$('file-preview-copy')?.addEventListener('click',async event=>{
  event.stopPropagation();
  const btn=event.currentTarget,text=$('file-preview-path')?.textContent||'';
  if(!text||typeof copyText!=='function')return;
  const ok=await copyText(text);
  btn.textContent=ok?'已复制':'复制失败';
  clearTimeout(btn.resetTimer);btn.resetTimer=setTimeout(()=>{btn.textContent='复制路径'},1400);
});
