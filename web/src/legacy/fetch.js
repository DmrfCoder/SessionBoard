// fetch() for board paths, and the request IDs that make a retried send idempotent.

const originalFetch=window.fetch.bind(window);
const fetch=(path,options)=>originalFetch(boardPath(path),options);

function newRequestId(){
  const bytes=new Uint8Array(16);
  if(globalThis.crypto?.getRandomValues)crypto.getRandomValues(bytes);else for(let i=0;i<bytes.length;i++)bytes[i]=Math.floor(Math.random()*256);
  return 'req_'+Date.now().toString(36)+'_'+Array.from(bytes,b=>b.toString(16).padStart(2,'0')).join('')
}
