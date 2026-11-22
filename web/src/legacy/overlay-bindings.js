// Event wiring of the image lightbox.

document.addEventListener('click',handleAttachmentLightboxClick,true);

$('lightbox').addEventListener('click',event=>{
  if(event.target===$('lightbox-image')){$('lightbox').classList.toggle('actual');return}
  closeLightbox()
});

$('lightbox-close').addEventListener('click',event=>{event.stopPropagation();closeLightbox()});

document.addEventListener('keydown',event=>{
  if(event.key!=='Escape')return;
  if(!$('lightbox').hidden){event.preventDefault();closeLightbox()}else if(typeof filePreviewOpen!=='undefined'&&filePreviewOpen){event.preventDefault();closeFilePreview()}
});
