// Legacy bridge to Tatai.i18n (web/src/i18n/zh-CN.js) with graceful fallback for minimal unit-test scopes.

function uiText(key,fallback,vars){
  if(typeof Tatai!=='undefined'&&Tatai.i18n&&typeof Tatai.i18n.t==='function')return Tatai.i18n.t(key,vars,fallback);
  let text=typeof fallback==='string'?fallback:key;
  if(vars&&typeof vars==='object')text=text.replace(/\{(\w+)\}/g,(_,name)=>(vars[name]!==undefined&&vars[name]!==null?String(vars[name]):''));
  return text
}
