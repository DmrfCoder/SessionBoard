'use strict';

const assert = require('node:assert/strict');
const {spawnSync} = require('node:child_process');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const {legacy} = require('./harness/frontend.cjs');

const scope = vm.createContext({TextEncoder});
vm.runInContext(legacy('message-cache.js'), scope);

const prefix = [
  {
    role: 'assistant', reply_source: 'cli', phase: 'final_answer', kind: 'worktree_deploy_event',
    request_id: 'req-1', images: [{}], tool_steps: [{}, {}], asks_question: true,
    worktree_conflict_child: true, worktree_conflict_state: 'running', worktree_conflict_manual: true,
    worktree_conflict_attempt: 0, worktree_deploy_child: true, event_state: 'queued', event_kind: 'deploy',
    dismissed: true, post_deploy_commit: {status: 'saved', commit: 'abc'}, trigger: {kind: 'workflow'},
    team_meta: {kind: 'role_reply', role_id: 'lead', is_intermediate: false, status: 'done', resolved: true,
      gate_verdict: 'pass', checkpoint_kind: 'stage_confirm', alert_id: 'alert-1', resolution: 'fixed'},
    text: '发\uD83D\uDE80',
  },
  null,
];

const changes = [
  ['role', 'event'], ['reply_source', 'app'], ['phase', 'commentary'], ['kind', 'system_trigger'],
  ['request_id', 'req-2'], ['images', []], ['tool_steps', [{}]], ['asks_question', false],
  ['worktree_conflict_child', false], ['worktree_conflict_state', 'blocked'], ['worktree_conflict_manual', false],
  ['worktree_conflict_attempt', 1], ['worktree_deploy_child', false], ['event_state', 'completed'],
  ['event_kind', 'integration'], ['dismissed', false], ['post_deploy_commit.status', 'blocked'],
  ['post_deploy_commit.commit', 'def'], ['trigger.kind', 'schedule'], ['team_meta.kind', 'system'],
  ['team_meta.role_id', 'reviewer'], ['team_meta.is_intermediate', true], ['team_meta.is_intermediate', null],
  ['team_meta.status', 'running'], ['team_meta.resolved', false], ['team_meta.resolved', null],
  ['team_meta.gate_verdict', 'reject'], ['team_meta.checkpoint_kind', 'spec_confirm'],
  ['team_meta.alert_id', 'alert-2'], ['team_meta.alert_state', 'reopened'], ['text', '改\uD83D\uDE80'],
];

function changePrefix(field, value) {
  const changed = structuredClone(prefix);
  const [key, nested] = field.split('.');
  if (nested) changed[0][key][nested] = value;
  else changed[0][key] = value;
  return changed
}

function pythonSignatures(inputs) {
  // Load the real signer without importing the host and SQLite adapters.
  const python = spawnSync(process.env.PYTHON || 'python3', ['-B', '-c', [
    'import ast, json, sys, zlib',
    'from pathlib import Path',
    'source = Path("tatai/core/transcripts.py")',
    'tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))',
    'tree.body = [node for node in tree.body if isinstance(node, ast.FunctionDef)',
    '             and node.name in {"_signature_bool", "transcript_prefix_sig_v2"}]',
    'scope = {"zlib": zlib}',
    'exec(compile(tree, str(source), "exec"), scope)',
    'print(json.dumps([scope["transcript_prefix_sig_v2"](items) for items in json.load(sys.stdin)]))',
  ].join('\n')], {cwd: path.resolve(__dirname, '..'), encoding: 'utf8', input: JSON.stringify(inputs)});
  assert.equal(python.status, 0, python.error || python.stderr);
  return JSON.parse(python.stdout);
}

test('the JavaScript v2 signature matches Python and rejects every changed historical field', () => {
  const variants = changes.map(([field, value]) => changePrefix(field, value));
  const inputs = [[], prefix, [{text: '自动触发🧪', kind: 'system_trigger', trigger: {kind: 'async_watch'}}], ...variants];
  const signatures = inputs.map(scope.prefixSigV2);
  assert.deepEqual(signatures, pythonSignatures(inputs));
  assert.equal(signatures[0], 'v2:0:0:00000000:00000000');
  assert.equal(signatures[1], 'v2:2:3:739c8cc1:57f5a307');

  const data = {start: prefix.length, messages: [{text: 'latest'}], prefix_sig_v2: signatures[1], prefix_sig: 'ignored'};
  assert.deepEqual(scope.mergeMessages(prefix, data), [...prefix, ...data.messages]);
  for (const [index, variant] of variants.entries()) {
    assert.equal(scope.mergeMessages(variant, data), null, changes[index][0]);
  }
});

test('a missing v2 signature uses the old prefix and an explicit invalid v2 signature is rejected', () => {
  const old = [{role: 'user', text: '问题🚀'}];
  const data = {start: old.length, messages: [{role: 'assistant', text: '回答'}], prefix_sig: scope.prefixSig(old)};
  assert.deepEqual(scope.mergeMessages(old, data), [...old, ...data.messages]);
  assert.equal(scope.mergeMessages(old, {...data, prefix_sig: 'old history drifted'}), null);
  assert.equal(scope.mergeMessages(old, {...data, prefix_sig_v2: null}), null);
});

test('window splice supports role_live shrink and rejects a changed retained window', () => {
  const old=[{text:'question'},{text:'process 1'},{text:'process 2'},{text:'process 3'}];
  const data={start:101,window_start:100,total:102,messages:[{text:'final'}],window_sig:scope.prefixSigV2(old.slice(0,1))};
  assert.deepEqual(scope.mergeMessages(old,data,100),[old[0],...data.messages]);
  assert.equal(scope.mergeMessages([{text:'drift'},...old.slice(1)],data,100),null);
  assert.deepEqual(scope.mergeMessages(old,{window_reset:true,start:900,messages:[{text:'tail'}]},100),[{text:'tail'}]);
  assert.deepEqual(scope.mergeMessages([],{start:900,window_start:900,messages:[{text:'cold tail'}]},0),[{text:'cold tail'}]);
  assert.equal(scope.mergeMessages([],{start:900,messages:[{text:'old protocol'}]}),null,'two-argument legacy behavior stays intact');
  assert.deepEqual(scope.mergeMessages(old,{start:0,messages:[{text:'full legacy'}]},100),[{text:'full legacy'}]);
});

test('older pages validate the absolute boundary and its three-message signature', () => {
  const current=[{text:'a'},{text:'b'},{text:'c'},{text:'d'}];
  const page={page:true,start:38,end:40,total:44,has_more:true,messages:[{text:'older1'},{text:'older2'}],
    next_anchor_sig:scope.prefixSigV2(current.slice(0,3))};
  const result=scope.mergeOlderMessagePage(current,40,page);
  assert.deepEqual(result.messages,[...page.messages,...current]);
  assert.equal(result.windowStart,38);
  assert.equal(scope.mergeOlderMessagePage(current,40,{...page,end:39}),null);
  assert.equal(scope.mergeOlderMessagePage(current,40,{...page,next_anchor_sig:'drift'}),null);
  const full=[...page.messages,...current];
  const legacy=scope.mergeOlderMessagePage(current,2,{messages:full});
  assert.deepEqual(legacy.messages,full);
  assert.equal(legacy.windowStart,0);
  assert.equal(scope.mergeOlderMessagePage(current,2,{messages:[{text:'wrong'}]}),null);
});

test('disk writes keep only 80 messages with an adjusted window while memory remains complete', () => {
  const writes=[];
  const cache=scope.createMessageCache({put:(...args)=>writes.push(args)},80);
  const messages=Array.from({length:150},(_,i)=>({text:String(i)}));
  cache.save('large',messages,9,'stamp',{windowStart:500,total:650,source:'user'});
  assert.equal(cache.peek('large').messages.length,150);
  const persisted=writes.at(-1)[1];
  assert.equal(persisted.messages.length,80);
  assert.equal(persisted.messages[0].text,'70');
  assert.equal(persisted.windowStart,570);
  assert.equal(persisted.total,650);
  cache.save('small',messages.slice(0,2),1);
  assert.equal(writes.at(-1)[1].windowStart,0);
  assert.equal(writes.at(-1)[1].total,2);
});


test('inline image mapping variants match Python and keep unmapped golden signatures', () => {
  const single=changePrefix('inline_images',[{source:'shots/图(1).png',url:'/api/sessions/test/images/2/0'}]);
  const multi=structuredClone(single);
  multi[0].inline_images.push({source:'clock:12&13.png',url:'/api/sessions/test/images/2/1'});
  const sourceChanged=structuredClone(multi),urlChanged=structuredClone(multi);
  sourceChanged[0].inline_images[0].source='other.png';
  urlChanged[0].inline_images[0].url='/api/sessions/test/images/3/0';
  const mixed=structuredClone(multi);mixed[0].inline_images.splice(1,0,null,[],false,42,'ignored');
  const inputs=[prefix,changePrefix('inline_images',[]),changePrefix('inline_images',[null,[],false,42,'ignored']),
    single,multi,sourceChanged,urlChanged,mixed,changePrefix('inline_images',[{}])];
  const signatures=inputs.map(scope.prefixSigV2);
  assert.deepEqual(signatures,pythonSignatures(inputs));
  for(const index of [0,1,2])assert.equal(signatures[index],'v2:2:3:739c8cc1:57f5a307');
  assert.notEqual(signatures[3],signatures[0]);
  for(const index of [3,5,6])assert.notEqual(signatures[index],signatures[4]);
  assert.equal(signatures[7],signatures[4]);
  assert.notEqual(signatures[8],signatures[0]);
});

test('old disk windows without mappings reject server image signatures and accept full healing', () => {
  const cached=[{role:'assistant',text:'![图](shots/shot.png)'}];
  const mapped=[{...cached[0],inline_images:[{source:'shots/shot.png',url:'/api/sessions/test/images/0/0'}]}];
  const latest=[{text:'latest'}];
  const delta={start:101,window_start:100,messages:latest,window_sig:scope.prefixSigV2(mapped)};
  assert.equal(scope.mergeMessages(cached,delta,100),null);
  assert.deepEqual(scope.mergeMessages(mapped,delta,100),[...mapped,...latest]);
  assert.equal(scope.mergeMessages(cached,{start:1,messages:latest,prefix_sig_v2:scope.prefixSigV2(mapped)}),null);
  assert.deepEqual(scope.mergeMessages(cached,{window_reset:true,start:100,messages:mapped},100),mapped);
});
