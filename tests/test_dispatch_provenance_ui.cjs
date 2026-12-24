const test=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const {legacy,page}=require('./harness/frontend.cjs');
const source='11111111-2222-4333-8444-555555555555';
function node(tag='span'){
  const n={tagName:tag.toUpperCase(),dataset:{},hidden:true,children:[],_text:'',
    appendChild(c){this.children.push(c)},append(...cs){this.children.push(...cs)}};
  Object.defineProperty(n,'textContent',{get(){return n._text+n.children.map(c=>c.textContent).join('')},set(v){n._text=v;n.children=[]}});
  return n;
}
function harness(){
  const el=node(),calls=[];let guest=false;
  const ctx=vm.createContext({document:{createElement:node},$:id=>id==='detail-dispatch-source'?el:null,
    tasks:[],isShareGuest:()=>guest,navigateToTask:(...args)=>calls.push(args),closeDetailMore:()=>calls.push('close')});
  vm.runInContext(legacy('task-row.js')+'\n'+legacy('task-view.js'),ctx);
  return {ctx,el,calls,guest:value=>guest=value};
}
const fixtures=[
  [{kind:'team',source_session_id:source,source_title:'原任务',source_role_mention:'1-2',source_team_name:'公司编队'},'编队 @1-2 派发','派发自：原任务（@1-2 · 公司编队）'],
  [{kind:'session',source_session_id:source,source_title:'原会话'},'会话派发','派发自：原会话'],
  [{kind:'schedule',schedule_name:'每日巡检'},'定时派发','由定时任务「每日巡检」派发'],
  [{kind:'api',caller:'工具'},'接口派发','由本地接口派发（工具）'],
];
test('dispatch badges cover all sources and hide human, integrator and guest',()=>{
  const h=harness();
  for(const [ds,label,title] of fixtures){const badge=h.ctx.taskDispatchBadge({dispatch_source:ds});assert.equal(badge.label,label);assert.equal(badge.title,title);assert.equal(badge.tone,'dispatch-'+ds.kind)}
  assert.equal(h.ctx.taskDispatchBadge({}),null);
  assert.equal(h.ctx.taskDispatchBadge({dispatch_source:fixtures[0][0],is_repo_integrator:true}),null);
  h.guest(true);assert.equal(h.ctx.taskDispatchBadge({dispatch_source:fixtures[0][0]}),null);
  assert.match(legacy('task-row.js'),/task-dispatch-tag/);
});
test('team detail jumps to source, preserves nodes and refreshes title',()=>{
  const h=harness(),task={dispatch_source:fixtures[0][0]};h.ctx.renderDetailDispatchSource(task);
  const chip=h.el.children[0];assert.equal(chip.tagName,'BUTTON');assert.match(chip.textContent,/派发自 ·原任务（@1-2 · 公司编队）/);
  assert.match(chip.title,/点击跳回原会话/);chip.onclick();assert.deepEqual(h.calls,['close',[source,true]]);
  h.ctx.renderDetailDispatchSource(task);assert.equal(h.el.children[0],chip);
  h.ctx.renderDetailDispatchSource({dispatch_source:{...task.dispatch_source,source_title:'最新标题'}});assert.match(h.el.textContent,/最新标题/);
});
test('session and scheduled source jump; removed or invalid source stays non-clickable',()=>{
  const h=harness();
  for(const kind of ['session','schedule']){h.ctx.renderDetailDispatchSource({dispatch_source:{kind,source_session_id:source,source_title:'来源',schedule_name:'巡检'}});assert.equal(h.el.children[0].tagName,'BUTTON')}
  assert.match(h.el.textContent,/定时派发 · 巡检/);
  h.ctx.renderDetailDispatchSource({dispatch_source:{kind:'session',source_session_id:source,source_exists:false}});assert.equal(h.el.children[0].tagName,'SPAN');assert.equal(h.el.children[0].onclick,undefined);
  h.ctx.tasks=[{session_id:source}];h.ctx.renderDetailDispatchSource({dispatch_source:{kind:'session',source_session_id:source,source_exists:false}});assert.equal(h.el.children[0].tagName,'BUTTON');
  h.ctx.renderDetailDispatchSource({dispatch_source:{kind:'team',source_session_id:'javascript:evil',source_title:'<script>'}});assert.equal(h.el.children[0].tagName,'SPAN');assert.match(h.el.textContent,/<script>/);
});
test('schedule and API chips, fallback tooltip, guest and empty clearing',()=>{
  const h=harness();
  h.ctx.renderDetailDispatchSource({dispatch_source:fixtures[2][0]});assert.equal(h.el.children[0].tagName,'SPAN');assert.equal(h.el.textContent,'定时派发 ·每日巡检');
  h.ctx.renderDetailDispatchSource({dispatch_source:{...fixtures[3][0],channel_resolution:'default_team_fallback'}});assert.equal(h.el.textContent,'本地接口派发 · 工具');assert.match(h.el.children[0].title,/未指定来源或编队，已按本机默认编队启动/);
  h.guest(true);h.ctx.renderDetailDispatchSource({dispatch_source:fixtures[0][0]});assert.equal(h.el.hidden,true);assert.equal(h.el.textContent,'');assert.equal(h.el.dataset.sig,undefined);
  h.guest(false);h.ctx.renderDetailDispatchSource({dispatch_source:fixtures[0][0]});h.ctx.renderDetailDispatchSource(null);assert.equal(h.el.hidden,true);assert.equal(h.el.children.length,0);
  assert.match(page(),/id="detail-dispatch-source" hidden/);
});
