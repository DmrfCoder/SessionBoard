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

test('the JavaScript v2 signature matches Python and rejects every changed historical field', () => {
  const variants = changes.map(([field, value]) => changePrefix(field, value));
  const inputs = [[], prefix, [{text: '自动触发🧪', kind: 'system_trigger', trigger: {kind: 'async_watch'}}], ...variants];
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
  const signatures = inputs.map(scope.prefixSigV2);
  assert.deepEqual(signatures, JSON.parse(python.stdout));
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
