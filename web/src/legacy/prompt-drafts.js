// Unsent follow-up text, kept per session.

// Each session keeps its own unsent follow-up text; switching sessions never carries it over.
function createDraftStore(storage,prefix){
  const memory=new Map();
  return{
    load(id){
      if(memory.has(id))return memory.get(id);
      try{return storage?.getItem(prefix+id)||''}catch(e){return ''}
    },
    save(id,text){
      if(!id)return;
      if(text)memory.set(id,text);else memory.delete(id);
      try{
        if(text)storage?.setItem(prefix+id,text);else storage?.removeItem(prefix+id)
      }catch(e){}
    }}
}
