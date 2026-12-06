// Catch up when the page becomes visible, gains focus or comes back online.

// The remote shell records the background duration and coalesces these events itself.
if(typeof Tatai==='undefined'||!Tatai.relay?.resume){
  document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible')resume()});
  addEventListener('focus',()=>resume());
  addEventListener('pageshow',()=>resume());
  addEventListener('online',()=>resume())
}
