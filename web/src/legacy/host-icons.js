// Host icons and the label of assistant messages.

const HOST_ICONS={
  claude:'<svg viewBox="0 0 16 16" aria-hidden="true"><rect width="16" height="16" rx="4" fill="#d97757"/><g stroke="#fff" stroke-width="1.6" stroke-linecap="round"><path d="M8 3.2v9.6M3.2 8h9.6M4.6 4.6l6.8 6.8M11.4 4.6l-6.8 6.8"/></g></svg>',
  codex:'<svg viewBox="0 0 16 16" aria-hidden="true"><rect width="16" height="16" rx="4" fill="#111827"/><path d="M4.2 5.2 7 8l-2.8 2.8" fill="none" stroke="#fff" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/><path d="M8.3 11h3.5" stroke="#fff" stroke-width="1.6" stroke-linecap="round"/></svg>',
  aiden_neon:'<svg viewBox="0 0 16 16" aria-hidden="true"><rect width="16" height="16" rx="4" fill="#4f46e5"/><path d="M8 2.5c.45 2.95 2.55 5.05 5.5 5.5-2.95.45-5.05 2.55-5.5 5.5-.45-2.95-2.55-5.05-5.5-5.5 2.95-.45 5.05-2.55 5.5-5.5Z" fill="#fff"/><circle cx="12.2" cy="3.8" r="1.15" fill="#38bdf8"/></svg>',
  trae:'<svg viewBox="0 0 16 16" aria-hidden="true"><rect width="16" height="16" rx="4" fill="#16a34a"/><path d="M4.3 4.8h7.4M8 4.8v6.8" stroke="#fff" stroke-width="1.7" stroke-linecap="round"/></svg>',
  antigravity:'<svg viewBox="0 0 16 16" aria-hidden="true"><rect width="16" height="16" rx="4" fill="#1a73e8"/><path d="M3.2 12.6C5 11.4 6.1 3.8 8 3.8s3 7.6 4.8 8.8M5.7 9.8c.7-.5 1.5-.8 2.3-.8s1.6.3 2.3.8" fill="none" stroke="#fff" stroke-width="1.7" stroke-linecap="round"/></svg>',
  team:'<svg viewBox="0 0 16 16" aria-hidden="true"><rect width="16" height="16" rx="4" fill="#2563eb"/><circle cx="5.3" cy="6" r="1.7" fill="#fff"/><circle cx="10.7" cy="6" r="1.7" fill="#93c5fd"/><path d="M2.7 12.2c0-1.6 1.2-2.6 2.7-2.6s2.7 1 2.7 2.6" fill="none" stroke="#fff" stroke-width="1.5" stroke-linecap="round"/><path d="M8.3 12.2c.1-1.4 1.1-2.3 2.4-2.3 1.3 0 2.3.9 2.4 2.3" fill="none" stroke="#93c5fd" stroke-width="1.4" stroke-linecap="round"/></svg>'};

let codexAppIcon=null,agyAppIcon=null; // false once the desktop app icon is unavailable on this Mac

function hostIcon(provider){
  const key=HOST_ICONS[provider]?provider:'codex';
  const icon=document.createElement('span');
  icon.className='host-icon';
  if(key==='codex'&&codexAppIcon!==false){
    const image=document.createElement('img');
    Tatai.net.image('/api/host-icons/codex.png',url=>image.src=url);
    image.alt='';
    image.addEventListener('error',()=>{codexAppIcon=false;icon.innerHTML=HOST_ICONS.codex},{once:true});
    icon.append(image)
  }else if(key==='antigravity'&&agyAppIcon!==false){
    const image=document.createElement('img');
    Tatai.net.image('/api/host-icons/antigravity.png',url=>image.src=url);
    image.alt='';
    image.addEventListener('error',()=>{agyAppIcon=false;icon.innerHTML=HOST_ICONS.antigravity},{once:true});
    icon.append(image)
  }else icon.innerHTML=HOST_ICONS[key];
  icon.title=providerName(key);
  icon.setAttribute('role','img');
  icon.setAttribute('aria-label',providerName(key));
  return icon
}

function assistantLabel(label,provider,process){
  label.classList.add('host-label');
  label.replaceChildren(hostIcon(provider),document.createTextNode(process?'过程记录':providerName(provider)))
}
