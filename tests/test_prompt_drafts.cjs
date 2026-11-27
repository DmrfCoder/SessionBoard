const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const html=fs.readFileSync(process.env.DASHBOARD_HTML||'assets/dashboard.html','utf8');
const code=html.slice(html.indexOf('  function createDraftStore('),html.indexOf('  let draftStorage='));
const env={};vm.createContext(env);vm.runInContext(code,env);
function storage(){const data=new Map();return{data,getItem:k=>data.has(k)?data.get(k):null,setItem:(k,v)=>data.set(k,String(v)),removeItem:k=>data.delete(k)}}
{
  const s=storage(),drafts=env.createDraftStore(s,'d:');
  drafts.save('A','写给 A 的话');
  assert.equal(drafts.load('A'),'写给 A 的话');
  assert.equal(drafts.load('B'),'','another session must not see A\'s draft');
  drafts.save('B','B 的草稿');assert.equal(drafts.load('A'),'写给 A 的话');
  drafts.save('A','');assert.equal(drafts.load('A'),'','sending clears only that session');
  assert.equal(s.data.has('d:A'),false);assert.equal(drafts.load('B'),'B 的草稿');
}
{
  const s=storage();env.createDraftStore(s,'d:').save('A','刷新前');
  assert.equal(env.createDraftStore(s,'d:').load('A'),'刷新前','drafts survive a page reload');
}
{
  const broken={getItem(){throw Error('blocked')},setItem(){throw Error('blocked')},removeItem(){throw Error('blocked')}};
  const drafts=env.createDraftStore(broken,'d:');drafts.save('A','仅内存');
  assert.equal(drafts.load('A'),'仅内存','blocked storage falls back to memory');
  assert.equal(env.createDraftStore(null,'d:').load('A'),'');
}
console.log('prompt drafts ok');
