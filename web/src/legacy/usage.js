// Usage figures: the last turn of a session and the account quota windows.

// Pending follow-up polls while the board samples a host's quota in the background.
let claudeUsageRetryTimer=0,agyUsageRetryTimer=0;

function durationText(ms){
  if(!Number.isFinite(ms))return '';
  const seconds=Math.max(0,ms/1000);
  if(seconds<60)return (seconds<10?seconds.toFixed(1):Math.round(seconds))+'秒';
  const minutes=Math.floor(seconds/60);
  return minutes<60?minutes+'分'+Math.round(seconds%60)+'秒':Math.floor(minutes/60)+'小时'+minutes%60+'分'
}

function compactTokens(n){
  if(!Number.isFinite(n))return '';
  if(n>=1e6)return (n/1e6).toFixed(1).replace(/\.0$/,'')+'M tok';
  if(n>=1e3)return Math.round(n/1e3)+'K tok';
  return numberFormat.format(n)+' tok'
}

function usageText(task){
  if(!task||task.status!=='completed')return '';
  const bits=[];
  if(task.last_error)bits.push('上一轮出错结束：'+String(task.last_error).replace(/\s+/g,' ').slice(0,80));
  if(Number.isFinite(task.last_turn_tokens))bits.push(compactTokens(task.last_turn_tokens));
  if(Number.isFinite(task.last_turn_duration_ms))bits.push(durationText(task.last_turn_duration_ms));
  return bits.length?bits.join(' · '):''
}

function quotaWindowName(minutes){
  if(minutes%1440===0)return minutes/1440+' 天';
  if(minutes%60===0)return minutes/60+' 小时';
  return minutes+' 分钟'
}

function resetIn(seconds,now=Date.now()/1000){
  const minutes=Math.max(0,Math.ceil((seconds-now)/60));
  if(minutes<1)return '即将重置';
  if(minutes<60)return minutes+' 分钟后重置';
  const hours=Math.floor(minutes/60),rest=minutes%60;
  if(hours<24)return hours+' 小时'+(rest?' '+rest+' 分':'')+'后重置';
  const days=Math.floor(hours/24),h=hours%24;
  return days+' 天'+(h?' '+h+' 小时':'')+'后重置'
}

function quotaLines(windows){
  return windows.map(window=>{
    const remaining=Math.round(window.remainingPercent);
    const line=document.createElement('span');
    line.className='quota-window'+(remaining<=15?' alert':'');
    const value=document.createElement('strong');
    value.textContent=numberFormat.format(remaining)+'%';
    line.append(quotaWindowName(window.windowDurationMins)+' ',value);
    if(Number.isFinite(window.resetsAt)){
      line.title='重置时间：'+new Date(window.resetsAt*1000).toLocaleString('zh-CN');
      const reset=document.createElement('span');
      reset.className='quota-reset';
      reset.textContent=resetIn(window.resetsAt);
      line.append(reset)
    }
    return line
  })
}

function quotaAge(seconds){
  const minutes=Math.max(0,Math.round((Date.now()/1000-seconds)/60));
  return minutes<1?'刚刚':minutes<60?minutes+' 分钟前':minutes<1440?Math.round(minutes/60)+' 小时前':Math.round(minutes/1440)+' 天前'
}

function quotaShortWindow(minutes){
  if(minutes%1440===0)return (minutes/1440)+'d';
  if(minutes%60===0)return (minutes/60)+'h';
  return minutes+'m'
}

function updateQuotaSummaryPill(host,windows,fallbackText=''){
  const pill=$('quota-pill-'+host),winEl=$('quota-pill-'+host+'-win'),valEl=$('quota-pill-'+host+'-val');
  if(!pill||!valEl)return;
  if(Array.isArray(windows)&&windows.length){
    let tight=windows[0];
    for(const w of windows){if(Number(w.remainingPercent)<Number(tight.remainingPercent))tight=w}
    const pct=Math.round(Number(tight.remainingPercent));
    const low=Number.isFinite(pct)&&pct<=15;
    pill.className='quota-pill'+(low?' low':'');
    if(winEl)winEl.textContent=quotaShortWindow(tight.windowDurationMins);
    valEl.textContent=numberFormat.format(pct)+'%';
    const label=host==='claude'?'Claude':host==='antigravity'?'Antigravity':'Codex';
    pill.title=label+'：'+windows.map(w=>quotaWindowName(w.windowDurationMins)+' '+numberFormat.format(Math.round(w.remainingPercent))+'%').join(' · ');
    return
  }
  pill.className='quota-pill unavailable';
  if(winEl)winEl.textContent='';
  valEl.textContent=fallbackText||'--'
}

async function loadClaudeUsage(force=false){
  const container=$('claude-quota-windows');
  if(!container)return;
  const forced=force===true;
  if(claudeUsageRetryTimer&&typeof clearTimeout==='function'){clearTimeout(claudeUsageRetryTimer);claudeUsageRetryTimer=0}
  if(forced){
    container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'正在同步配额…'}));
    updateQuotaSummaryPill('claude',null,'…')
  }
  try{
    const response=await fetch('/api/claude-usage-limits'+(forced?'?refresh=1':''),{cache:'no-store'});
    if(!response.ok)throw Error('claude usage');
    const data=await readJson(response);
    if(data.sampling&&!forced){claudeUsageRetryTimer=setTimeout(()=>loadClaudeUsage(false),3200)}
    const extra=Array.isArray(data.extraModels)&&data.extraModels.length?'（子模型周剩余：'+data.extraModels.map(m=>m.model+' '+numberFormat.format(Math.round(m.remainingPercent))+'%').join('、')+'）':'';
    const row=$('claude-quota');
    if(row)row.title='Claude 账号的用量窗口，通过 claude /usage 或状态栏同步'+extra;
    if(data.windows?.length){
      updateQuotaSummaryPill('claude',data.windows);
      const age=document.createElement('button');
      age.type='button';
      age.className='quota-age quota-jump';
      age.title='点击立即从 claude 刷新最新配额'+extra;
      age.textContent='更新于 '+quotaAge(data.sampledAt)+(data.windows.some(window=>Number.isFinite(window.resetsAt))?'':' · App 未提供重置时间');
      age.addEventListener('click',()=>loadClaudeUsage(true));
      container.replaceChildren(...quotaLines(data.windows),age);
      return
    }
    if(data.cliMissing){
      updateQuotaSummaryPill('claude',null,'--');
      container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'未安装 claude 命令行'}));
      return
    }
    updateQuotaSummaryPill('claude',null,data.sampling&&!data.authRequired?'…':data.authRequired?'未登录':'--');
    const hint=Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:data.sampling&&!data.authRequired?'正在读取配额…':data.authRequired?'终端运行 claude 登录后显示':'打开 Claude App 后显示'});
    const sync=document.createElement('button');
    sync.type='button';
    sync.className='quota-jump';
    sync.textContent='点此同步';
    sync.title='点击立即从 claude 读取最新配额';
    sync.addEventListener('click',()=>loadClaudeUsage(true));
    container.replaceChildren(hint,sync)
  }catch(e){
    updateQuotaSummaryPill('claude',null,'--');
    container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'暂时无法读取配额'}))
  }
}

async function loadUsageLimits(){
  const container=$('quota-windows');
  try{
    const response=await fetch('/api/usage-limits',{cache:'no-store'});
    if(!response.ok)throw Error('usage limits');
    const data=await readJson(response);
    if(!data.windows?.length)throw Error('no quota windows');
    updateQuotaSummaryPill('codex',data.windows);
    container.replaceChildren(...quotaLines(data.windows))
  }catch(e){
    updateQuotaSummaryPill('codex',null,'--');
    container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'暂时无法读取配额'}))
  }
}

async function loadAntigravityUsage(force=false){
  const container=$('antigravity-quota-windows');
  if(!container)return;
  const forced=force===true;
  if(agyUsageRetryTimer&&typeof clearTimeout==='function'){clearTimeout(agyUsageRetryTimer);agyUsageRetryTimer=0}
  if(forced){
    container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'正在同步配额…'}));
    updateQuotaSummaryPill('antigravity',null,'…')
  }
  try{
    const response=await fetch('/api/antigravity-usage-limits'+(forced?'?refresh=1':''),{cache:'no-store'});
    if(!response.ok)throw Error('antigravity usage');
    const data=await readJson(response);
    if(data.sampling&&!forced){agyUsageRetryTimer=setTimeout(()=>loadAntigravityUsage(false),3500)}
    if(data.windows?.length){
      updateQuotaSummaryPill('antigravity',data.windows);
      const age=document.createElement('button');
      age.type='button';
      age.className='quota-age quota-jump';
      age.title='点击立即从 agy 刷新最新配额'+(data.planTier?'（当前套餐：'+data.planTier+'）':'');
      age.textContent='更新于 '+quotaAge(data.sampledAt)+(data.windows.some(window=>Number.isFinite(window.resetsAt))?'':' · 未提供重置时间');
      age.addEventListener('click',()=>loadAntigravityUsage(true));
      container.replaceChildren(...quotaLines(data.windows),age);
      return
    }
    if(data.cliMissing){
      updateQuotaSummaryPill('antigravity',null,'--');
      container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'未安装 agy 命令行'}));
      return
    }
    updateQuotaSummaryPill('antigravity',null,data.sampling&&!data.authRequired?'…':'未登录');
    const hint=Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:data.sampling&&!data.authRequired?'正在读取配额…':'终端运行 agy 登录后显示',title:'Antigravity 桌面端不落盘配额文件；在终端运行一次 agy 完成登录（约 10 秒），之后看板即可自动同步剩余额度'});
    const sync=document.createElement('button');
    sync.type='button';
    sync.className='quota-jump';
    sync.textContent='点此同步';
    sync.title='完成 agy 登录后点击立即读取剩余额度';
    sync.addEventListener('click',()=>loadAntigravityUsage(true));
    container.replaceChildren(hint,sync)
  }catch(e){
    updateQuotaSummaryPill('antigravity',null,'--');
    container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'暂时无法读取配额'}))
  }
}
