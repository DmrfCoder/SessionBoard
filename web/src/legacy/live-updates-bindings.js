// Catch up when the page becomes visible, gains focus or comes back online.

document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible')resume()});
addEventListener('focus',resume);
addEventListener('pageshow',resume);
addEventListener('online',resume);
