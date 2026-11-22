#!/usr/bin/env python3
"""Drive one Codex turn through `codex app-server` (JSON-RPC over stdio) and answer its approval requests.

Standard library only. Every line sent and received is appended to --log as JSONL with a timestamp.

  --probe                       no model call: initialize, model/list, permissionProfile/list, then
                                thread/start (ephemeral) once per --probe-policies entry to see which
                                approvalPolicy / sandbox values this app-server accepts
  --approval / --sandbox        thread and turn policy (approvalPolicy: untrusted | on-request | never |
                                '{"granular": {...}}'; sandbox: read-only | workspace-write | danger-full-access)
  --decide                      comma list consumed per approval request, last one repeats:
                                accept | acceptForSession | decline | cancel | never (no answer)
  --delay / --interrupt-after / --crash-after   as in the Claude spike

Hooks are turned off for this app-server process only with `--disable hooks`, so the board's Codex plugin
(session-board@personal) does not report the spike's threads to a running board; nothing is written to
~/.codex/config.toml. (`-c plugins."session-board@personal".enabled=false` does NOT stop the plugin's hooks:
`hooks/list` still lists them. Verified with a zero-model-call `hooks/list` comparison.)
"""
import argparse
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
import time

APPROVAL_METHODS = {
    'item/commandExecution/requestApproval',
    'item/fileChange/requestApproval',
    'item/permissions/requestApproval',
    'execCommandApproval',
    'applyPatchApproval',
}
LEGACY = {'accept': 'approved', 'acceptForSession': 'approved_for_session', 'decline': 'denied', 'cancel': 'abort'}


def resolve_codex():
    for root in (Path('/Applications/ChatGPT.app/Contents/Resources'), Path('/Applications/Codex.app/Contents/Resources')):
        candidate = root / 'codex-cli/bin/codex'
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which('codex') or 'codex'


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--cwd', default=os.getcwd())
    p.add_argument('--prompt', default=None)
    p.add_argument('--model', default=None)
    p.add_argument('--effort', default='low')
    p.add_argument('--approval', default='on-request')
    p.add_argument('--sandbox', default='workspace-write')
    p.add_argument('--decide', default='accept')
    p.add_argument('--delay', type=float, default=0.0)
    p.add_argument('--interrupt-after', type=float, default=None)
    p.add_argument('--crash-after', type=float, default=None)
    p.add_argument('--resume', default=None, help='thread id to resume instead of thread/start')
    p.add_argument('--ephemeral', action='store_true')
    p.add_argument('--keep-plugin', action='store_true')
    p.add_argument('--probe', action='store_true')
    p.add_argument('--inspect', default=None, metavar='THREAD',
                   help='no model call: thread/read the last turns of THREAD, then thread/resume it and list '
                        'what the server sends within 10 seconds')
    p.add_argument('--probe-policies', default='untrusted,on-request,never,{"granular":{"sandbox_approval":true,'
                   '"rules":true,"skill_approval":true,"request_permissions":true,"mcp_elicitations":true}}')
    p.add_argument('--timeout', type=float, default=1800.0)
    p.add_argument('--log', default=None)
    return p.parse_args(argv)


def policy_value(text):
    text = text.strip()
    return json.loads(text) if text.startswith('{') else text


def sandbox_policy(mode, cwd):
    if mode == 'read-only':
        return {'type': 'readOnly', 'networkAccess': False}
    if mode == 'workspace-write':
        return {'type': 'workspaceWrite', 'writableRoots': [cwd], 'networkAccess': False,
                'excludeTmpdirEnvVar': False, 'excludeSlashTmp': False}
    return {'type': 'dangerFullAccess'}


class Rpc:
    def __init__(self, cmd, cwd, log_path):
        self.proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, bufsize=1, encoding='utf-8',
                                     errors='replace', start_new_session=True)
        self.log = open(log_path, 'a', encoding='utf-8')
        self.lock = threading.Lock()
        self.inbox = queue.Queue()
        self.next_id = 0
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()

    def _log(self, direction, msg):
        with self.lock:
            self.log.write(json.dumps({'t': round(time.time(), 3), 'dir': direction, 'msg': msg},
                                      ensure_ascii=False) + '\n')
            self.log.flush()

    def _read(self):
        for raw in self.proc.stdout:
            raw = raw.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                msg = {'_raw': raw[:2000]}
            self._log('in', msg)
            self.inbox.put(msg)
        self.inbox.put(None)

    def _read_err(self):
        for raw in self.proc.stderr:
            self._log('stderr', raw.rstrip('\n')[:2000])

    def send(self, msg):
        self._log('out', msg)
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + '\n')
        self.proc.stdin.flush()

    def request(self, method, params, timeout=60, on_other=None):
        self.next_id += 1
        rid = self.next_id
        self.send({'id': rid, 'method': method, 'params': params})
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                msg = self.inbox.get(timeout=0.5)
            except queue.Empty:
                continue
            if msg is None:
                raise RuntimeError('app-server exited')
            if msg.get('id') == rid and 'method' not in msg:
                return msg
            if on_other:
                on_other(msg)
        raise RuntimeError('timeout waiting for ' + method)


def answer_for(method, decision, params):
    if method == 'item/permissions/requestApproval':
        if decision in ('decline', 'cancel'):
            return {'permissions': {}, 'scope': 'turn'}
        return {'permissions': params.get('permissions') or {},
                'scope': 'session' if decision == 'acceptForSession' else 'turn'}
    if method in ('execCommandApproval', 'applyPatchApproval'):
        legacy = LEGACY[decision]
        return {'decision': {'denied': {'rejection': 'declined on the board'}} if legacy == 'denied' else legacy}
    return {'decision': decision}


def main(argv=None):
    args = parse_args(argv)
    log_path = args.log or str(Path(args.cwd) / ('rpc-%d.jsonl' % time.time()))
    cmd = [resolve_codex(), 'app-server', '--listen', 'stdio://']
    if not args.keep_plugin:
        cmd += ['--disable', 'hooks']
    print('command:', ' '.join(cmd), flush=True)
    rpc = Rpc(cmd, args.cwd, log_path)
    with open(Path(log_path).with_suffix('.pid'), 'w') as fh:
        fh.write(str(rpc.proc.pid))
    events = []
    rpc.request('initialize', {'clientInfo': {'name': 'tatai-approval-spike', 'version': '0.0.1'},
                               'capabilities': {'experimentalApi': True}}, on_other=events.append)
    rpc.send({'method': 'initialized', 'params': {}})

    if args.probe:
        models = rpc.request('model/list', {}, on_other=events.append).get('result') or {}
        rows = models.get('data') or models.get('models') or []
        print('models:', json.dumps([{k: m.get(k) for k in ('id', 'model', 'displayName', 'isDefault',
                                                             'defaultReasoningEffort')} for m in rows],
                                    ensure_ascii=False)[:3000])
        prof = rpc.request('permissionProfile/list', {'cwd': args.cwd}, on_other=events.append)
        print('permissionProfile/list:', json.dumps(prof.get('result') or prof.get('error'), ensure_ascii=False)[:2000])
        policies = []
        text = args.probe_policies
        while text:
            if text.startswith('{'):
                depth = 0
                for i, ch in enumerate(text):
                    depth += ch == '{'
                    depth -= ch == '}'
                    if depth == 0:
                        policies.append(text[:i + 1])
                        text = text[i + 1:].lstrip(',')
                        break
            else:
                head, _, text = text.partition(',')
                policies.append(head)
        for pol in policies:
            for sb in ('read-only', 'workspace-write', 'danger-full-access'):
                resp = rpc.request('thread/start', {'cwd': args.cwd, 'approvalPolicy': policy_value(pol),
                                                    'sandbox': sb, 'ephemeral': True,
                                                    **({'model': args.model} if args.model else {})},
                                   on_other=events.append)
                result = resp.get('result') or {}
                print('thread/start approvalPolicy=%s sandbox=%s -> %s' % (
                    pol, sb, json.dumps(resp.get('error') or {k: result.get(k) for k in (
                        'approvalPolicy', 'sandbox', 'approvalsReviewer', 'model')}, ensure_ascii=False)[:600]),
                    flush=True)
        rpc.proc.terminate()
        print('rpc log:', log_path)
        return 0

    if args.inspect:
        # No model call: how did the last turn of this thread end, and does resuming it re-send anything?
        read = rpc.request('thread/read', {'threadId': args.inspect, 'includeTurns': True}, on_other=events.append)
        turns = ((read.get('result') or {}).get('thread') or {}).get('turns') or []
        for turn in turns[-2:]:
            print('turn %s status=%s error=%s items=%s' % (turn.get('id'), turn.get('status'), turn.get('error'),
                  [(i.get('type'), i.get('status')) for i in turn.get('items') or []]), flush=True)
        resumed = rpc.request('thread/resume', {'threadId': args.inspect, 'excludeTurns': True,
                                                'approvalPolicy': policy_value(args.approval),
                                                'sandbox': args.sandbox}, on_other=events.append)
        print('thread/resume ->', json.dumps(resumed.get('error') or {k: (resumed.get('result') or {}).get(k)
                                                                     for k in ('approvalPolicy',)}, ensure_ascii=False))
        end = time.monotonic() + 10
        while time.monotonic() < end:
            try:
                msg = rpc.inbox.get(timeout=0.5)
            except queue.Empty:
                continue
            if msg and msg.get('method'):
                print('after resume:', msg.get('method'), 'id' in msg and 'REQUEST' or '', flush=True)
        rpc.proc.terminate()
        print('rpc log:', log_path)
        return 0

    if not args.prompt:
        raise SystemExit('--prompt is required unless --probe or --inspect')
    plan = [x.strip() for x in args.decide.split(',') if x.strip()]
    common = {'cwd': args.cwd, 'approvalPolicy': policy_value(args.approval), 'sandbox': args.sandbox}
    if args.model:
        common['model'] = args.model
    if args.resume:
        resp = rpc.request('thread/resume', dict(common, threadId=args.resume, excludeTurns=True), on_other=events.append)
    else:
        resp = rpc.request('thread/start', dict(common, ephemeral=bool(args.ephemeral)), on_other=events.append)
    if 'error' in resp:
        print('thread error:', resp['error'])
        return 1
    thread = (resp.get('result') or {}).get('thread') or {}
    thread_id = thread.get('id')
    print('thread:', thread_id, 'policy:', json.dumps({k: (resp.get('result') or {}).get(k) for k in
                                                       ('approvalPolicy', 'sandbox', 'model')}, ensure_ascii=False),
          flush=True)
    turn = {'threadId': thread_id, 'input': [{'type': 'text', 'text': args.prompt}],
            'approvalPolicy': policy_value(args.approval), 'sandboxPolicy': sandbox_policy(args.sandbox, args.cwd),
            'cwd': args.cwd}
    if args.model:
        turn['model'] = args.model
    if args.effort:
        turn['effort'] = args.effort
    started = rpc.request('turn/start', turn, on_other=events.append)
    turn_id = ((started.get('result') or {}).get('turn') or {}).get('id')
    print('turn:', turn_id, json.dumps(started.get('error'), ensure_ascii=False) if 'error' in started else '',
          flush=True)

    pending = {}
    seen = []
    items = {}
    interrupted = False
    deadline = time.monotonic() + args.timeout
    backlog = list(events)
    completed = None
    while time.monotonic() < deadline and completed is None:
        now = time.monotonic()
        for rid, item in list(pending.items()):
            if args.crash_after is not None and now - item['arrived'] >= args.crash_after:
                print('simulating a board crash (app-server pid %d)' % rpc.proc.pid, flush=True)
                os._exit(9)
            if args.interrupt_after is not None and not interrupted and now - item['arrived'] >= args.interrupt_after:
                interrupted = True
                rpc.next_id += 1
                rpc.send({'id': rpc.next_id, 'method': 'turn/interrupt', 'params': {'threadId': thread_id,
                                                                                    'turnId': turn_id}})
            if item['decision'] != 'never' and now >= item['answer_at']:
                rpc.send({'id': rid, 'result': answer_for(item['method'], item['decision'], item['params'])})
                pending.pop(rid)
        if backlog:
            msg = backlog.pop(0)
        else:
            try:
                msg = rpc.inbox.get(timeout=0.5)
            except queue.Empty:
                continue
        if msg is None:
            break
        method = msg.get('method')
        params = msg.get('params') or {}
        if method in APPROVAL_METHODS and 'id' in msg:
            decision = plan[min(len(seen), len(plan) - 1)] if plan else 'accept'
            pending[msg['id']] = {'method': method, 'params': params, 'decision': decision,
                                  'arrived': time.monotonic(), 'answer_at': time.monotonic() + args.delay}
            related = items.get(params.get('itemId'))
            seen.append({'method': method, 'params': params, 'decision': decision, 'item': related})
            print('approval %s -> %s\n  params=%s\n  item=%s' % (method, decision,
                  json.dumps(params, ensure_ascii=False)[:1500], json.dumps(related, ensure_ascii=False)[:1500]),
                  flush=True)
        elif method == 'item/tool/requestUserInput' and 'id' in msg:
            answers = {}
            for q in params.get('questions') or []:
                opts = q.get('options') or []
                answers[str(q.get('id'))] = {'answers': [opts[0]['label'] if opts else 'ok']}
            rpc.send({'id': msg['id'], 'result': {'answers': answers}})
        elif method and 'id' in msg:
            rpc.send({'id': msg['id'], 'error': {'code': -32601, 'message': 'unsupported by spike'}})
        elif method in ('item/started', 'item/completed'):
            item = params.get('item') or {}
            if item.get('type') in ('commandExecution', 'fileChange'):
                items[item.get('id')] = {k: item.get(k) for k in ('type', 'command', 'cwd', 'status', 'changes',
                                                                   'exitCode', 'aggregatedOutput')}
                print('%s %s %s' % (method, item.get('type'), json.dumps(items[item.get('id')], ensure_ascii=False)[:800]),
                      flush=True)
        elif method == 'serverRequest/resolved':
            print('serverRequest/resolved', json.dumps(params, ensure_ascii=False), flush=True)
            pending.pop(params.get('requestId'), None)
        elif method == 'turn/completed':
            completed = params
            print('turn/completed', json.dumps(params, ensure_ascii=False)[:1200], flush=True)
        elif method == 'item/agentMessage/delta':
            pass
    rpc.proc.terminate()
    try:
        rpc.proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        rpc.proc.kill()
    print('approvals seen:', len(seen), 'thread:', thread_id)
    print('rpc log:', log_path)
    return 0


if __name__ == '__main__':
    sys.exit(main())
