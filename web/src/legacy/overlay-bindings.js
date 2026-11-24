// Event wiring of the image lightbox.

document.addEventListener('click',handleAttachmentLightboxClick,true);

$('lightbox').addEventListener('click',event=>{
  if(event.target===$('lightbox-image')){$('lightbox').classList.toggle('actual');return}
  closeLightbox()
});

$('lightbox-close').addEventListener('click',event=>{event.stopPropagation();closeLightbox()});

$('detail-more-btn')?.addEventListener('click',event=>{event.stopPropagation();toggleDetailMore()});
$('open-app')?.addEventListener('click',()=>{closeDetailMore()});
document.addEventListener('pointerdown',event=>{
  if(!detailMoreOpen)return;
  const wrap=$('detail-more-wrap');
  if(wrap&&!wrap.contains?.(event.target))closeDetailMore()
});

$('question-close')?.addEventListener('click',()=>{if(typeof dismissQuestionPanel==='function')dismissQuestionPanel()});
$('reopen-question-btn')?.addEventListener('click',()=>{
  if($('reopen-question-btn')?.dataset?.mode==='nudge-question'){
    if(typeof nudgeMissingQuestionCard==='function')nudgeMissingQuestionCard();
    return
  }
  if(typeof reopenQuestionPanel==='function')reopenQuestionPanel()
});
$('detail-status')?.addEventListener('click',()=>{if(typeof questionGroups!=='undefined'&&questionGroups.length&&typeof isQuestionDismissed==='function'&&isQuestionDismissed()&&typeof reopenQuestionPanel==='function')reopenQuestionPanel()});

document.addEventListener('keydown',event=>{
  if(event.key!=='Escape')return;
  if(!$('lightbox').hidden){event.preventDefault();closeLightbox()}
  else if(typeof filePreviewOpen!=='undefined'&&filePreviewOpen){event.preventDefault();closeFilePreview()}
  else if(detailMoreOpen){event.preventDefault();closeDetailMore()}
  else if(typeof titleEditSessionId!=='undefined'&&titleEditSessionId&&typeof cancelTitleEdit==='function'){event.preventDefault();cancelTitleEdit(true)}
  else if(typeof rowTitleEditSessionId!=='undefined'&&rowTitleEditSessionId&&typeof cancelRowTitleEdit==='function'){event.preventDefault();cancelRowTitleEdit(true)}
  else if($('question-panel')&&!$('question-panel').hidden&&typeof dismissQuestionPanel==='function'){event.preventDefault();dismissQuestionPanel()}
});
