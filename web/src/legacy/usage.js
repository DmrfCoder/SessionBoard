// Usage figures: the last turn of a session and the account quota windows.

// Pending follow-up polls while the board samples a host's quota in the background.
let claudeUsageRetryTimer=0,agyUsageRetryTimer=0;
const QUOTA_HOSTS=['codex','aiden_neon','claude','antigravity'];
let quotaInstalledHosts={codex:null,aiden_neon:false,claude:null,antigravity:null};
let quotaHasWindows={codex:false,aiden_neon:false,claude:false,antigravity:false};
let quotaCliMissing={codex:false,aiden_neon:true,claude:false,antigravity:false};

function resetQuotaVisibilityState(installedMap=null){
  quotaHasWindows={codex:false,aiden_neon:false,claude:false,antigravity:false};
  quotaCliMissing={codex:false,aiden_neon:true,claude:false,antigravity:false};
  quotaInstalledHosts={
    codex:typeof installedMap?.codex==='boolean'?installedMap.codex:null,
    aiden_neon:typeof installedMap?.aiden_neon==='boolean'?installedMap.aiden_neon:false,
    claude:typeof installedMap?.claude==='boolean'?installedMap.claude:null,
    antigravity:typeof installedMap?.antigravity==='boolean'?installedMap.antigravity:null,
  };
  for(const host of QUOTA_HOSTS){
    if(typeof $!=='function')break;
    updateQuotaSummaryPill(host,null,'…');
    const container=$(host==='codex'?'quota-windows':host+'-quota-windows');
    if(container&&typeof document!=='undefined')container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'正在读取…'}));
  }
  syncQuotaVisibility()
}

function setInstalledHosts(installedMap){
  if(!installedMap||typeof installedMap!=='object')return;
  for(const host of QUOTA_HOSTS){
    if(typeof installedMap[host]==='boolean')quotaInstalledHosts[host]=installedMap[host];
  }
  syncQuotaVisibility()
}

function isQuotaHostVisible(host){
  if(quotaHasWindows[host])return true;
  if(host==='aiden_neon')return quotaInstalledHosts.aiden_neon===true;
  if(typeof tasks!=='undefined'&&Array.isArray(tasks)&&tasks.some(t=>t&&(t.provider||'codex')===host))return true;
  if(quotaInstalledHosts[host]===false)return false;
  if(quotaInstalledHosts[host]===true)return true;
  return !quotaCliMissing[host]
}

function syncQuotaVisibility(){
  if(typeof $!=='function')return;
  let visibleCount=0;
  for(const host of QUOTA_HOSTS){
    const show=isQuotaHostVisible(host);
    if(show)visibleCount++;
    const pill=$('quota-pill-'+host);
    if(pill)pill.hidden=!show;
    globalThis.Tatai?.quotaUsage?.setHostVisible?.(host,show);
  }
  const wrap=$('quota-bar-wrap');
  if(wrap)wrap.hidden=visibleCount===0
}

function durationText(ms){
  if(!Number.isFinite(ms))return '';
  const seconds=Math.max(0,ms/1000);
  if(seconds<9.95)return seconds.toFixed(1)+'秒';
  const totalSec=Math.round(seconds);
  if(totalSec<60)return totalSec+'秒';
  const minutes=Math.floor(totalSec/60);
  const remSec=totalSec%60;
  if(minutes<60)return minutes+'分'+remSec+'秒';
  return Math.floor(minutes/60)+'小时'+(minutes%60)+'分'
}

function durationTextLive(ms){
  if(!Number.isFinite(ms))return '';
  const totalSec=Math.max(0,Math.floor(ms/1000));
  if(totalSec<60)return totalSec+'秒';
  const minutes=Math.floor(totalSec/60);
  const remSec=totalSec%60;
  if(minutes<60)return minutes+'分'+(remSec<10?'0':'')+remSec+'秒';
  const hours=Math.floor(minutes/60);
  const remMin=minutes%60;
  return hours+'小时'+(remMin?remMin+'分':'')
}

function compactTokens(n){
  if(!Number.isFinite(n))return '';
  if(n>=1e6)return (n/1e6).toFixed(1).replace(/\.0$/,'')+'M tok';
  if(n>=1e3)return Math.round(n/1e3)+'K tok';
  return numberFormat.format(n)+' tok'
}

function exactTokensText(n){
  if(!Number.isFinite(n))return '';
  return typeof numberFormat!=='undefined'&&numberFormat?.format?numberFormat.format(Math.round(n)):String(Math.round(n))
}

function normalizeEpochMs(val){
  if(typeof val==='number'&&Number.isFinite(val)&&val>0)return val<1e12?val*1000:val;
  if(typeof val==='string'&&val.trim()){
    const num=Number(val.trim());
    if(Number.isFinite(num)&&num>0)return num<1e12?num*1000:num;
    const ms=Date.parse(val);
    if(Number.isFinite(ms)&&ms>0)return ms
  }
  return 0
}

function selectedTurnMetrics(task){
  if(!task||typeof selected==='undefined'||selected!==task.session_id)return null;
  const history=typeof serverMessages!=='undefined'&&Array.isArray(serverMessages)?serverMessages:[];
  const latestTurnMessage=history.findLast(m=>(m?.role==='user'||m?.role==='assistant'||m?.kind==='system_trigger')&&
    m.kind!=='user_confirmation'&&m.team_meta?.kind!=='user_confirmation'&&m.kind!=='compaction');
  if(task.worktree_conflict_running!==true&&latestTurnMessage?.worktree_conflict_child!==true&&
    typeof currentTurnMetrics!=='undefined'&&currentTurnMetrics&&typeof currentTurnMetrics==='object')return currentTurnMetrics;
  for(let i=history.length-1;i>=0;i--){
    const m=history[i];
    if(m?.worktree_conflict_child===true||m?.kind==='user_confirmation'||m?.team_meta?.kind==='user_confirmation')continue;
    if(m?.role==='assistant'&&m.turn_metrics&&typeof m.turn_metrics==='object')return m.turn_metrics;
    if(m?.role==='user'||m?.kind==='system_trigger')break
  }
  return null
}

function liveTurnStartMs(task,liveMetrics){
  if(task?.worktree_deploy_running===true&&task.team?.status!=='running'){
    const handoff=task.worktree?.deploy_handoff||task.worktree?.auto_merge?.deploy_handoff;
    return normalizeEpochMs(task.turn_started_at)||normalizeEpochMs(handoff?.started_at)||
      normalizeEpochMs(handoff?.request_at)||normalizeEpochMs(handoff?.at)
  }
  const m=liveMetrics||selectedTurnMetrics(task);
  const boundary=task&&typeof selected!=='undefined'&&selected===task.session_id&&
    typeof serverMessages!=='undefined'&&Array.isArray(serverMessages)
    ?serverMessages.findLast(item=>(item?.role==='user'||item?.kind==='system_trigger')&&item.worktree_conflict_child!==true):null;
  const boundaryMs=normalizeEpochMs(boundary?.timestamp);
  const start=normalizeEpochMs(m?.started_at)||normalizeEpochMs(task?.turn_started_at);
  if(boundary?.kind==='system_trigger'&&boundaryMs>0)return Math.max(start,boundaryMs);
  const fallback=start||normalizeEpochMs(task?.prompt_at)||boundaryMs;
  if(fallback>0)return fallback;
  if(typeof followup!=='undefined'&&followup&&['starting','running'].includes(followup.status)){
    const fms=normalizeEpochMs(followup.submitted_at);
    if(fms>0)return fms
  }
  return 0
}

function turnUsageBreakdownLines(usage){
  if(!usage||typeof usage!=='object')return [];
  const total=Number.isFinite(usage.tokens)?usage.tokens:(Number.isFinite(usage.total_tokens)?usage.total_tokens:null);
  if(total===null)return [];
  const parts=[];
  if(Number.isFinite(usage.input_tokens)&&usage.input_tokens>0)parts.push('输入 '+exactTokensText(usage.input_tokens));
  if(Number.isFinite(usage.cache_read_tokens)&&usage.cache_read_tokens>0)parts.push('缓存命中 '+exactTokensText(usage.cache_read_tokens));
  if(Number.isFinite(usage.cache_write_tokens)&&usage.cache_write_tokens>0)parts.push('缓存写入 '+exactTokensText(usage.cache_write_tokens));
  if(Number.isFinite(usage.output_tokens)&&usage.output_tokens>0)parts.push('输出 '+exactTokensText(usage.output_tokens));
  if(Number.isFinite(usage.reasoning_tokens)&&usage.reasoning_tokens>0)parts.push('推理 '+exactTokensText(usage.reasoning_tokens));
  const lines=['Token 消耗：'+exactTokensText(total)+' tok'+(parts.length?'（'+parts.join(' · ')+'）':'')];
  if(Number.isFinite(usage.steps)&&usage.steps>1)lines.push('模型调用：'+usage.steps+' 步');
  return lines
}

function turnUsageTooltip(metrics,opts={}){
  if(!metrics||typeof metrics!=='object')return '';
  const lines=[];
  const dur=Number.isFinite(opts.elapsedMs)?opts.elapsedMs:(Number.isFinite(metrics.duration_ms)?metrics.duration_ms:null);
  if(dur!==null){
    lines.push((opts.live?'当前处理耗时：':'处理耗时：')+(opts.live?durationTextLive(dur):durationText(dur)));
  }
  if(opts.live&&Number.isFinite(opts.startedMs)&&opts.startedMs>0){
    try{lines.push('开始时间：'+new Date(opts.startedMs).toLocaleTimeString('zh-CN'))}catch{}
  }
  lines.push(...turnUsageBreakdownLines(metrics));
  if(Number.isFinite(opts.sessionTotalTokens)&&opts.sessionTotalTokens>0){
    lines.push('会话累计：'+exactTokensText(opts.sessionTotalTokens)+' tok');
  }
  return lines.join('\n')
}

function turnMetricsBadgeText(metrics){
  if(!metrics||typeof metrics!=='object')return '';
  const bits=[];
  if(Number.isFinite(metrics.duration_ms))bits.push(durationText(metrics.duration_ms));
  const tok=Number.isFinite(metrics.tokens)?metrics.tokens:(Number.isFinite(metrics.total_tokens)?metrics.total_tokens:null);
  if(tok!==null)bits.push(compactTokens(tok));
  return bits.join(' · ')
}

function liveTurnMetricsInfo(task,nowMs=Date.now(),liveMetrics=null){
  if(!task||task.worktree_conflict_running===true)return null;
  const deploying=task.worktree_deploy_running===true&&task.team?.status!=='running';
  const running=deploying||(task.team?(task.team.status==='running'):(task.status==='running'||(typeof selected!=='undefined'&&selected===task.session_id&&typeof followup!=='undefined'&&['starting','running'].includes(followup?.status))));
  if(!running)return null;
  const m=deploying?null:liveMetrics||selectedTurnMetrics(task);
  const startedMs=liveTurnStartMs(task,m);
  const elapsedMs=startedMs>0?Math.max(0,nowMs-startedMs):(Number.isFinite(m?.duration_ms)?m.duration_ms:null);
  let usageObj=null;
  if(m&&Number.isFinite(m.tokens))usageObj=m;
  else if(task.current_turn_usage&&Number.isFinite(task.current_turn_usage.total_tokens))usageObj=task.current_turn_usage;
  else if(Number.isFinite(task.current_turn_tokens))usageObj={tokens:task.current_turn_tokens};
  const tok=usageObj?(Number.isFinite(usageObj.tokens)?usageObj.tokens:usageObj.total_tokens):null;
  const bits=[];
  if(elapsedMs!==null)bits.push('已用时 '+durationTextLive(elapsedMs));
  if(Number.isFinite(tok))bits.push(compactTokens(tok));
  if(!bits.length)return null;
  const tip=turnUsageTooltip(usageObj||{},{live:true,elapsedMs,startedMs,sessionTotalTokens:task.total_tokens});
  return {text:bits.join(' · '),title:tip,elapsedMs,tokens:tok}
}

function detailUsageIsRunning(task){
  return task?.worktree_conflict_running!==true&&(task?.status==='running'||task?.worktree_deploy_running===true)
}

function usageText(task,nowMs=Date.now(),liveMetrics=null){
  if(!task)return '';
  if(detailUsageIsRunning(task)){
    const live=liveTurnMetricsInfo(task,nowMs,liveMetrics);
    return live?live.text:''
  }
  if(task.status!=='completed'&&task.worktree_conflict_running!==true)return '';
  const m=liveMetrics||selectedTurnMetrics(task);
  const bits=[];
  if(task.last_error)bits.push('上一轮出错结束：'+String(task.last_error).replace(/\s+/g,' ').slice(0,80));
  const dur=Number.isFinite(task.last_turn_duration_ms)?task.last_turn_duration_ms:(Number.isFinite(m?.duration_ms)?m.duration_ms:null);
  const tok=Number.isFinite(task.last_turn_tokens)?task.last_turn_tokens:(Number.isFinite(m?.tokens)?m.tokens:null);
  if(dur!==null)bits.push('耗时 '+durationText(dur));
  if(tok!==null)bits.push(compactTokens(tok));
  return bits.length?bits.join(' · '):''
}

function usageTooltip(task,nowMs=Date.now(),liveMetrics=null){
  if(!task)return '';
  if(detailUsageIsRunning(task)){
    const live=liveTurnMetricsInfo(task,nowMs,liveMetrics);
    return live?live.title:''
  }
  if(task.status!=='completed'&&task.worktree_conflict_running!==true)return '';
  const m=liveMetrics||selectedTurnMetrics(task);
  const dur=Number.isFinite(task.last_turn_duration_ms)?task.last_turn_duration_ms:(Number.isFinite(m?.duration_ms)?m.duration_ms:null);
  const usageSrc=(task.last_turn_usage&&Number.isFinite(task.last_turn_usage.total_tokens))?task.last_turn_usage:(m&&Number.isFinite(m.tokens)?m:(Number.isFinite(task.last_turn_tokens)?{tokens:task.last_turn_tokens}:null));
  const merged=usageSrc?{...usageSrc,duration_ms:dur}:(dur!==null?{duration_ms:dur}:null);
  return merged?turnUsageTooltip(merged,{sessionTotalTokens:task.total_tokens}):''
}

function contextTokensShort(tokens){
  return tokens>=1000?Math.round(tokens/1000)+'K':exactTokensText(tokens)
}

const CLAUDE_CTX_WARN_TOKENS=180000;
const CLAUDE_CTX_DANGER_TOKENS=300000;
const CLAUDE_COLD_CACHE_MIN_TOKENS=100000;
const CLAUDE_COLD_CACHE_IDLE_SEC=55*60;

function taskContextHealth(task,nowMs=Date.now()){
  const tokens=task?.context_tokens,limit=task?.context_limit;
  if(!Number.isFinite(tokens)||tokens<=0)return null;
  const hasLimit=Number.isFinite(limit)&&limit>0;
  const ratio=hasLimit?tokens/limit:0;
  const isClaude=task?.provider==='claude';
  const isTeam=!!task?.team?.enabled;
  const isRunning=task?.status==='running'||task?.status==='launching'||task?.team?.status==='running';
  const lastSec=Number(task?.last_activity_at||task?.updated_at||0);
  const idleSec=(lastSec>0&&Number.isFinite(nowMs))?Math.max(0,Math.floor(nowMs/1000-lastSec)):0;
  const coldCache=!!(isClaude&&!isTeam&&!isRunning&&tokens>=CLAUDE_COLD_CACHE_MIN_TOKENS&&idleSec>=CLAUDE_COLD_CACHE_IDLE_SEC);
  let level='normal';
  if(ratio>=0.85||(isClaude&&(tokens>=CLAUDE_CTX_DANGER_TOKENS||(coldCache&&tokens>=200000)))){
    level='danger';
  }else if(ratio>=0.7||(isClaude&&(tokens>=CLAUDE_CTX_WARN_TOKENS||coldCache))){
    level='warning';
  }
  const suggestCarryOver=!isTeam&&!isRunning&&task?.is_repo_integrator!==true&&task?.is_draft_creating!==true&&
    (level==='danger'||(isClaude&&(tokens>=200000||coldCache))||(!isClaude&&ratio>=0.75));
  return {tokens,limit:hasLimit?limit:0,ratio,isClaude,coldCache,idleSec,level,suggestCarryOver};
}

let worktreeDeployUsageTimer=null;

function syncWorktreeDeployUsageTimer(task){
  // The regular timer follows the parent team status. Tick here while only its deployment is active.
  const needsTick=current=>current?.worktree_deploy_running===true&&
    (current.team?current.team.status!=='running':current.status!=='running');
  if(!needsTick(task)){
    if(worktreeDeployUsageTimer!==null)clearInterval(worktreeDeployUsageTimer);
    worktreeDeployUsageTimer=null;
    return
  }
  if(worktreeDeployUsageTimer!==null||typeof setInterval!=='function')return;
  worktreeDeployUsageTimer=setInterval(()=>{
    const current=typeof selected!=='undefined'&&selected&&!(typeof draft!=='undefined'&&draft)&&
      typeof tasks!=='undefined'?tasks.find(item=>item.session_id===selected):null;
    if(!needsTick(current)){syncWorktreeDeployUsageTimer(current);return}
    if(typeof document!=='undefined'&&document.visibilityState==='hidden')return;
    renderDetailUsage(current);
    const thinking=$('messages')?.querySelector?.('.live-thinking-card');
    if(thinking&&typeof updateLiveThinkingCard==='function'){
      const info=liveTurnMetricsInfo(current);
      updateLiveThinkingCard(thinking,info?.text,info?.title)
    }
  },1000);
  worktreeDeployUsageTimer?.unref?.()
}

function renderDetailUsage(task,nowMs=Date.now()){
  const el=typeof $==='function'?$('detail-usage'):null;
  if(!el)return;
  const suppressTeamUsage=!!task?.team?.enabled&&!(detailUsageIsRunning(task)&&task.team.status!=='running');
  const text=suppressTeamUsage?'':usageText(task,nowMs);
  el.textContent=text;
  el.title=suppressTeamUsage?'':usageTooltip(task,nowMs);
  el.hidden=suppressTeamUsage;
  el.classList?.toggle?.('is-live',!!(!suppressTeamUsage&&detailUsageIsRunning(task)&&text));
  syncWorktreeDeployUsageTimer(task);
  const badge=$('detail-context-usage');
  if(!badge)return;
  const tokens=task?.context_tokens,limit=task?.context_limit;
  badge.hidden=!Number.isFinite(tokens)||tokens<=0||!Number.isFinite(limit)||limit<=0;
  if(badge.hidden)return;
  const health=taskContextHealth(task,nowMs);
  const ratio=tokens/limit,percent=Math.floor(ratio*100+1e-9);
  const compactions=Number.isFinite(task?.compaction_count)&&task.compaction_count>=0?Math.floor(task.compaction_count):0;
  const level=health?.level||(ratio>=0.85?'danger':ratio>=0.7?'warning':'normal');
  badge.className='context-usage'+(level==='danger'?' is-danger':level==='warning'?' is-warning':'');
  badge.textContent='上下文 '+contextTokensShort(tokens)+'/'+contextTokensShort(limit)+' ('+percent+'%)'
    +(compactions>0?' · 压缩 '+compactions+' 次':'')
    +(health?.coldCache?' · 缓存已冷':'');
  const sourceRole=(!task.team||task.team.enabled!==false)&&typeof task.context_source_role==='string'?task.context_source_role.trim():'';
  const costHint=health?.coldCache
    ?(' · 缓存已过期，续聊将触发约 '+contextTokensShort(tokens)+' 全量缓存重写')
    :(health?.isClaude&&tokens>=CLAUDE_CTX_WARN_TOKENS?' · 上下文较高，建议点击「新会话接力」节省额度':'');
  badge.title='上下文 '+exactTokensText(tokens)+' / '+exactTokensText(limit)+' Token · 已压缩 '+compactions+' 次'
    +(sourceRole?' · 当前角色: '+sourceRole:'')
    +costHint
}

function quotaWindowName(minutes,win=null){
  if(typeof win?.windowLabel==='string'&&win.windowLabel.trim())return win.windowLabel.trim();
  if(minutes%1440===0)return minutes/1440+' 天';
  if(minutes%60===0)return minutes/60+' 小时';
  return minutes+' 分钟'
}

function formatQuotaPercent(value,precise=false){
  const n=Number(value);
  if(!Number.isFinite(n))return '0%';
  if(!precise)return numberFormat.format(Math.round(n))+'%';
  const rounded=Math.round(n*100)/100;
  return (Number.isInteger(rounded)?numberFormat.format(rounded):String(rounded))+'%'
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

function quotaLines(windows,opts={}){
  const precise=opts?.precise===true;
  return windows.map(window=>{
    const remaining=Math.round(window.remainingPercent);
    const line=document.createElement('span');
    line.className='quota-window'+(remaining<=15?' alert':'');
    const value=document.createElement('strong');
    value.textContent=formatQuotaPercent(window.remainingPercent,precise);
    line.append(quotaWindowName(window.windowDurationMins,window)+' ',value);
    if(Number.isFinite(window.resetsAt)){
      const tips=[];
      if(Number.isFinite(window.windowStartAt))tips.push('窗口开始：'+new Date(window.windowStartAt*1000).toLocaleString('zh-CN'));
      tips.push('重置时间：'+new Date(window.resetsAt*1000).toLocaleString('zh-CN'));
      if(precise)tips.push('无周额度限制');
      line.title=tips.join(' · ');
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

function quotaShortWindow(minutes,win=null){
  if(typeof win?.shortWindowLabel==='string'&&win.shortWindowLabel.trim())return win.shortWindowLabel.trim();
  if(minutes%1440===0)return (minutes/1440)+'d';
  if(minutes%60===0)return (minutes/60)+'h';
  return minutes+'m'
}

function updateQuotaSummaryPill(host,windows,fallbackText='',opts=null){
  const pill=$('quota-pill-'+host),winEl=$('quota-pill-'+host+'-win'),valEl=$('quota-pill-'+host+'-val');
  if(!pill||!valEl)return;
  const label=host==='claude'?'Claude':host==='antigravity'?'Antigravity':host==='aiden_neon'?'Gemini Neon (Aiden)':'Codex';
  const action='查看 '+label+' 额度消耗';
  if(Array.isArray(windows)&&windows.length){
    let tight=windows[0];
    for(const w of windows){if(Number(w.remainingPercent)<Number(tight.remainingPercent))tight=w}
    const pct=Math.round(Number(tight.remainingPercent));
    const low=Number.isFinite(pct)&&pct<=15;
    pill.className='quota-pill'+(low?' low':'');
    if(winEl)winEl.textContent=quotaShortWindow(tight.windowDurationMins,tight);
    valEl.textContent=numberFormat.format(pct)+'%';
    globalThis.Tatai?.quotaUsage?.updateLimit(host,valEl.textContent);
    const precise=host==='aiden_neon';
    pill.setAttribute?.('aria-label',action+'，'+quotaWindowName(tight.windowDurationMins,tight)+'剩余 '+valEl.textContent);
    const summary=windows.map(w=>quotaWindowName(w.windowDurationMins,w)+' '+formatQuotaPercent(w.remainingPercent,precise)+(precise&&Number.isFinite(w.resetsAt)?' · '+resetIn(w.resetsAt):'')).join(' · ');
    pill.title=label+'：'+summary+(precise?'（无周额度限制）':'');
    return
  }
  const offline=opts?.offline===true;
  pill.className='quota-pill '+(offline?'low is-offline':'unavailable');
  if(winEl)winEl.textContent='';
  valEl.textContent=fallbackText||(offline?'离线':'--');
  pill.title=offline&&opts?.offlineTitle?opts.offlineTitle:action;
  pill.setAttribute?.('aria-label',offline&&opts?.offlineTitle?(action+'，'+opts.offlineTitle):action);
  globalThis.Tatai?.quotaUsage?.updateLimit(host,valEl.textContent)
}

async function loadClaudeUsage(force=false){
  if(typeof isShareGuest==='function'&&isShareGuest())return;
  const container=$('claude-quota-windows');
  if(!container)return;
  const myEpoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const stale=()=>typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch);
  const forced=force===true;
  if(claudeUsageRetryTimer&&typeof clearTimeout==='function'){clearTimeout(claudeUsageRetryTimer);claudeUsageRetryTimer=0}
  if(forced){
    container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'正在同步配额…'}));
    updateQuotaSummaryPill('claude',null,'…')
  }
  try{
    const response=await fetch('/api/claude-usage-limits'+(forced?'?refresh=1':''),{cache:'no-store'});
    if(stale())return;
    if(!response.ok)throw Error('claude usage');
    const data=await readJson(response);
    if(stale())return;
    if(typeof data.installed==='boolean')quotaInstalledHosts.claude=data.installed;
    quotaHasWindows.claude=Boolean(data.windows?.length);
    quotaCliMissing.claude=Boolean(data.cliMissing&&!data.windows?.length);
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
      syncQuotaVisibility();
      return
    }
    if(data.cliMissing){
      updateQuotaSummaryPill('claude',null,'--');
      container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'未安装 claude 命令行'}));
      syncQuotaVisibility();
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
    container.replaceChildren(hint,sync);
    syncQuotaVisibility()
  }catch(e){
    if(stale())return;
    quotaHasWindows.claude=false;
    updateQuotaSummaryPill('claude',null,'--');
    container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'暂时无法读取配额'}));
    syncQuotaVisibility()
  }
}

async function loadAidenUsage(force=false){
  if(typeof isShareGuest==='function'&&isShareGuest())return;
  const container=$('aiden_neon-quota-windows');
  if(!container)return;
  const myEpoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const stale=()=>typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch);
  const forced=force===true;
  if(forced){
    container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'正在同步配额…'}));
    updateQuotaSummaryPill('aiden_neon',null,'…')
  }
  try{
    const response=await fetch('/api/aiden-usage-limits'+(forced?'?refresh=1':''),{cache:'no-store'});
    if(stale())return;
    if(response.status===404){
      quotaInstalledHosts.aiden_neon=false;
      quotaHasWindows.aiden_neon=false;
      quotaCliMissing.aiden_neon=true;
      syncQuotaVisibility();
      return
    }
    if(!response.ok)throw Error('aiden usage');
    const data=await readJson(response);
    if(stale())return;
    const installed=Boolean(data.installed||data.windows?.length);
    quotaInstalledHosts.aiden_neon=installed;
    quotaHasWindows.aiden_neon=Boolean(data.windows?.length);
    quotaCliMissing.aiden_neon=!installed;
    if(!installed){
      updateQuotaSummaryPill('aiden_neon',null,'--');
      syncQuotaVisibility();
      return
    }
    if(data.windows?.length){
      updateQuotaSummaryPill('aiden_neon',data.windows);
      const age=document.createElement('button');
      age.type='button';
      age.className='quota-age quota-jump';
      age.title='点击立即从 Aiden 本地网关刷新 gemini-4-neon 最新 24 小时额度（无周额度限制）';
      age.textContent='更新于 '+quotaAge(data.updatedAt||Date.now()/1000);
      age.addEventListener('click',()=>loadAidenUsage(true));
      container.replaceChildren(...quotaLines(data.windows,{precise:true}),age);
      syncQuotaVisibility();
      return
    }
    const offline=Boolean(data.gatewayOffline);
    updateQuotaSummaryPill('aiden_neon',null,offline?'离线':'--',offline?{
      offline:true,
      offlineTitle:'Aiden 本地网关已离线，轻快通道暂不可用',
    }:null);
    const hint=Object.assign(document.createElement('span'),{
      className:'quota-unavailable',
      textContent:offline?'Aiden 本地网关未启动':'暂时无法读取配额',
    });
    const sync=document.createElement('button');
    sync.type='button';
    sync.className='quota-jump';
    sync.textContent='点此同步';
    sync.title='点击连接 Aiden 本地网关并读取 gemini-4-neon 24 小时额度';
    sync.addEventListener('click',()=>loadAidenUsage(true));
    container.replaceChildren(hint,sync);
    syncQuotaVisibility()
  }catch(e){
    if(stale())return;
    quotaHasWindows.aiden_neon=false;
    if(quotaInstalledHosts.aiden_neon===true){
      updateQuotaSummaryPill('aiden_neon',null,'--');
      container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'暂时无法读取配额'}));
    }
    syncQuotaVisibility()
  }
}

async function loadUsageLimits(){
  if(typeof isShareGuest==='function'&&isShareGuest())return;
  const container=$('quota-windows');
  const myEpoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const stale=()=>typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch);
  try{
    const response=await fetch('/api/usage-limits',{cache:'no-store'});
    if(stale())return;
    if(!response.ok)throw Error('usage limits');
    const data=await readJson(response);
    if(stale())return;
    if(typeof data.installed==='boolean')quotaInstalledHosts.codex=data.installed;
    quotaHasWindows.codex=Boolean(data.windows?.length);
    quotaCliMissing.codex=Boolean(data.installed===false&&!data.windows?.length);
    if(!data.windows?.length){
      updateQuotaSummaryPill('codex',null,'--');
      container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:data.installed===false?'未安装 Codex':'暂时无法读取配额'}));
      syncQuotaVisibility();
      return
    }
    updateQuotaSummaryPill('codex',data.windows);
    const age=Number.isFinite(data.updatedAt)?Object.assign(document.createElement('span'),{
      className:'quota-age',textContent:'更新于 '+quotaAge(data.updatedAt),
    }):null;
    container.replaceChildren(...quotaLines(data.windows),...(age?[age]:[]));
    syncQuotaVisibility()
  }catch(e){
    if(stale())return;
    quotaHasWindows.codex=false;
    updateQuotaSummaryPill('codex',null,'--');
    container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'暂时无法读取配额'}));
    syncQuotaVisibility()
  }
}

async function loadAntigravityUsage(force=false){
  if(typeof isShareGuest==='function'&&isShareGuest())return;
  const container=$('antigravity-quota-windows');
  if(!container)return;
  const myEpoch=typeof currentComputerEpoch==='function'?currentComputerEpoch():'';
  const stale=()=>typeof isCurrentComputerEpoch==='function'&&!isCurrentComputerEpoch(myEpoch);
  const forced=force===true;
  if(agyUsageRetryTimer&&typeof clearTimeout==='function'){clearTimeout(agyUsageRetryTimer);agyUsageRetryTimer=0}
  if(forced){
    container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'正在同步配额…'}));
    updateQuotaSummaryPill('antigravity',null,'…')
  }
  try{
    const response=await fetch('/api/antigravity-usage-limits'+(forced?'?refresh=1':''),{cache:'no-store'});
    if(stale())return;
    if(!response.ok)throw Error('antigravity usage');
    const data=await readJson(response);
    if(stale())return;
    if(typeof data.installed==='boolean')quotaInstalledHosts.antigravity=data.installed;
    quotaHasWindows.antigravity=Boolean(data.windows?.length);
    quotaCliMissing.antigravity=Boolean(data.cliMissing&&!data.windows?.length);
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
      syncQuotaVisibility();
      return
    }
    if(data.cliMissing){
      updateQuotaSummaryPill('antigravity',null,'--');
      container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'未安装 agy 命令行'}));
      syncQuotaVisibility();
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
    container.replaceChildren(hint,sync);
    syncQuotaVisibility()
  }catch(e){
    if(stale())return;
    quotaHasWindows.antigravity=false;
    updateQuotaSummaryPill('antigravity',null,'--');
    container.replaceChildren(Object.assign(document.createElement('span'),{className:'quota-unavailable',textContent:'暂时无法读取配额'}));
    syncQuotaVisibility()
  }
}
