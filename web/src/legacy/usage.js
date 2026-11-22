// Usage figures: the last turn of a session and the account quota windows.

function durationText(ms){
  if(!Number.isFinite(ms))return '';
  const seconds=Math.max(0,ms/1000);
  if(seconds<60)return (seconds<10?seconds.toFixed(1):Math.round(seconds))+'秒';
  const minutes=Math.floor(seconds/60);
  return minutes<60?minutes+'分'+Math.round(seconds%60)+'秒':Math.floor(minutes/60)+'小时'+minutes%60+'分'
}

function usageText(task){
  if(!task||task.status!=='completed')return '';
  const bits=[];
  if(task.last_error)bits.push('上一轮出错结束：'+String(task.last_error).replace(/\s+/g,' ').slice(0,80));
  if(Number.isFinite(task.last_turn_tokens))bits.push(numberFormat.format(task.last_turn_tokens)+' Token');
  if(Number.isFinite(task.last_turn_duration_ms))bits.push(durationText(task.last_turn_duration_ms));
  return bits.length?'最近一轮 · '+bits.join(' · '):''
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
    const line=document.createElement('span');
    line.className='quota-window';
    const value=document.createElement('strong');
    value.textContent=numberFormat.format(Math.round(window.remainingPercent))+'%';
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

async function loadClaudeUsage(){
  const container=$('claude-quota-windows');
  try{
    const response=await fetch('/api/claude-usage-limits',{cache:'no-store'});
    if(!response.ok)throw Error('claude usage');
    const data=await readJson(response);
    if(!data.windows?.length){
      container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'打开 Claude App 后显示'}));
      return
    }
    const age=Object.assign(document.createElement('span'),{className:'quota-age',textContent:'更新于 '+quotaAge(data.sampledAt)+(data.windows.some(window=>Number.isFinite(window.resetsAt))?'':' · App 未提供重置时间')});
    container.replaceChildren(...quotaLines(data.windows),age)
  }catch(e){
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
    container.replaceChildren(...quotaLines(data.windows))
  }catch(e){
    container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'暂时无法读取配额'}))
  }
}

async function loadAntigravityUsage(force=false){
  const container=$('antigravity-quota-windows');
  if(!container)return;
  if(force)container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'正在同步配额…'}));
  try{
    const response=await fetch('/api/antigravity-usage-limits'+(force?'?refresh=1':''),{cache:'no-store'});
    if(!response.ok)throw Error('antigravity usage');
    const data=await readJson(response);
    if(data.windows?.length){
      const age=document.createElement('button');
      age.type='button';
      age.className='quota-age quota-jump';
      age.style.textDecoration='none';
      age.title='点击立即从 agy 刷新最新配额'+(data.planTier?'（当前套餐：'+data.planTier+'）':'');
      age.textContent='更新于 '+quotaAge(data.sampledAt)+(data.windows.some(window=>Number.isFinite(window.resetsAt))?'':' · 未提供重置时间');
      age.addEventListener('click',()=>loadAntigravityUsage(true));
      container.replaceChildren(...quotaLines(data.windows),age);
      return
    }
    if(data.sampling&&!force){setTimeout(()=>loadAntigravityUsage(false),3500)}
    if(data.cliMissing){
      container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'未安装 agy 命令行'}));
      return
    }
    const hint=Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:data.sampling&&!data.authRequired?'正在读取配额…':'终端运行 agy 登录后显示',title:'Antigravity 桌面端不落盘配额文件；在终端运行一次 agy 完成登录（约 10 秒），之后看板即可自动同步剩余额度'});
    const sync=document.createElement('button');
    sync.type='button';
    sync.className='quota-jump';
    sync.textContent='点此同步';
    sync.title='完成 agy 登录后点击立即读取剩余额度';
    sync.addEventListener('click',()=>loadAntigravityUsage(true));
    container.replaceChildren(hint,sync)
  }catch(e){
    container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'暂时无法读取配额'}))
  }
}
