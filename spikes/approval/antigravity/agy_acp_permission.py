#!/usr/bin/env python3
"""Drive one Antigravity turn through `agy acp` (Agent Client Protocol, JSON-RPC over stdio) and answer
its `session/request_permission` requests. Standard library only.

  --probe            no model call: initialize + session/new, print the agent's modes, models and capabilities
  --mode             ACP session mode set before the prompt: default | accept-edits | auto | plan
  --decide           comma list consumed per permission request, last one repeats:
                     allow_once | allow_always | reject_once | reject_always | cancelled | never (no answer)
  --cancel-after     send a session/cancel notification this many seconds after a request arrives
  --crash-after      exit abruptly (no answer) this many seconds after a request arrives
  --resume ID        session/resume (or session/load) an existing conversation instead of session/new
  --inspect          no model call: with --resume, list what the agent sends within 10 seconds of resuming
  --skip-permissions start `agy acp --dangerously-skip-permissions` (the turbo tier)

Every line sent and received is appended to --log as JSONL with a timestamp.
Note: the board's Antigravity plugin cannot be disabled for a single `agy` process (its switch lives in
the CLI's config.json), so its hooks still report this session to a running board.
"""
import argparse
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--cwd', default=os.getcwd())
    p.add_argument('--agy', default='agy')
    p.add_argument('--prompt', default=None)
    p.add_argument('--model', default='gemini-3.8-flash-low')
    p.add_argument('--mode', default='default')
    p.add_argument('--decide', default='allow_once')
    p.add_argument('--delay', type=float, default=0.0)
    p.add_argument('--cancel-after', type=float, default=None)
    p.add_argument('--crash-after', type=float, default=None)
    p.add_argument('--resume', default=None)
    p.add_argument('--probe', action='store_true')
    p.add_argument('--inspect', action='store_true',
                   help='no model call: with --resume, list what the agent sends within 10 seconds of resuming')
    p.add_argument('--skip-permissions', action='store_true', help='start `agy acp --dangerously-skip-permissions`')
    p.add_argument('--timeout', type=float, default=1800.0)
    p.add_argument('--log', default=None)
    return p.parse_args(argv)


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
        msg = dict(msg, jsonrpc='2.0')
        self._log('out', msg)
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + '\n')
        self.proc.stdin.flush()

    def call(self, method, params):
        self.next_id += 1
        self.send({'id': self.next_id, 'method': method, 'params': params})
        return self.next_id

    def wait(self, rid, timeout=60, on_other=None):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                msg = self.inbox.get(timeout=0.5)
            except queue.Empty:
                continue
            if msg is None:
                raise RuntimeError('agy acp exited')
            if msg.get('id') == rid and 'method' not in msg:
                return msg
            if on_other:
                on_other(msg)
        raise RuntimeError('timeout waiting for response %s' % rid)


def pick_option(options, decision):
    for opt in options or []:
        if opt.get('kind') == decision:
            return opt.get('optionId')
    return None


def main(argv=None):
    args = parse_args(argv)
    log_path = args.log or str(Path(args.cwd) / ('acp-%d.jsonl' % time.time()))
    rpc = Rpc([args.agy, 'acp'] + (['--dangerously-skip-permissions'] if args.skip_permissions else []),
              args.cwd, log_path)
    with open(Path(log_path).with_suffix('.pid'), 'w') as fh:
        fh.write(str(rpc.proc.pid))
    backlog = []
    init = rpc.wait(rpc.call('initialize', {'protocolVersion': 1, 'clientCapabilities': {
        'fs': {'readTextFile': False, 'writeTextFile': False}, 'terminal': False}}), on_other=backlog.append)
    print('initialize:', json.dumps((init.get('result') or {}).get('agentCapabilities'), ensure_ascii=False)[:600])
    if args.resume:
        resp = rpc.wait(rpc.call('session/resume', {'sessionId': args.resume, 'cwd': args.cwd, 'mcpServers': []}),
                        on_other=backlog.append)
        session_id = args.resume
    else:
        resp = rpc.wait(rpc.call('session/new', {'cwd': args.cwd, 'mcpServers': []}), timeout=120,
                        on_other=backlog.append)
        session_id = (resp.get('result') or {}).get('sessionId')
    if 'error' in resp:
        print('session error:', json.dumps(resp['error'], ensure_ascii=False))
        return 1
    result = resp.get('result') or {}
    print('session:', session_id, 'modes:', json.dumps(result.get('modes'), ensure_ascii=False)[:800])
    if args.inspect:
        for msg in backlog:
            print('during resume:', msg.get('method'), json.dumps(msg.get('params'), ensure_ascii=False)[:300])
        end = time.monotonic() + 10
        while time.monotonic() < end:
            try:
                msg = rpc.inbox.get(timeout=0.5)
            except queue.Empty:
                continue
            if msg is None:
                break
            print('after resume:', msg.get('method'), 'REQUEST' if 'id' in msg else '',
                  json.dumps(msg.get('params'), ensure_ascii=False)[:300], flush=True)
    if args.probe or args.inspect:
        rpc.proc.terminate()
        print('acp log:', log_path)
        return 0
    if not args.prompt:
        raise SystemExit('--prompt is required unless --probe')
    for method, params in (('session/set_mode', {'sessionId': session_id, 'modeId': args.mode}),
                           ('session/set_model', {'sessionId': session_id, 'modelId': args.model})):
        r = rpc.wait(rpc.call(method, params), on_other=backlog.append)
        print(method, '->', json.dumps(r.get('error') or r.get('result'), ensure_ascii=False)[:300])
    plan = [x.strip() for x in args.decide.split(',') if x.strip()]
    prompt_id = rpc.call('session/prompt', {'sessionId': session_id,
                                            'prompt': [{'type': 'text', 'text': args.prompt}]})
    pending, seen, cancelled = {}, [], False
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        now = time.monotonic()
        for rid, item in list(pending.items()):
            if args.crash_after is not None and now - item['arrived'] >= args.crash_after:
                print('simulating a board crash (agy pid %d)' % rpc.proc.pid, flush=True)
                os._exit(9)
            if args.cancel_after is not None and not cancelled and now - item['arrived'] >= args.cancel_after:
                cancelled = True
                rpc.send({'method': 'session/cancel', 'params': {'sessionId': session_id}})
            if item['decision'] != 'never' and now >= item['answer_at']:
                if item['decision'] == 'cancelled':
                    outcome = {'outcome': 'cancelled'}
                else:
                    outcome = {'outcome': 'selected',
                               'optionId': pick_option(item['params'].get('options'), item['decision'])}
                rpc.send({'id': rid, 'result': {'outcome': outcome}})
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
        if msg.get('id') == prompt_id and 'method' not in msg:
            print('session/prompt ->', json.dumps(msg.get('result') or msg.get('error'), ensure_ascii=False)[:800])
            break
        if method == 'session/request_permission' and 'id' in msg:
            params = msg.get('params') or {}
            decision = plan[min(len(seen), len(plan) - 1)] if plan else 'allow_once'
            pending[msg['id']] = {'params': params, 'decision': decision, 'arrived': time.monotonic(),
                                  'answer_at': time.monotonic() + args.delay}
            seen.append(params)
            print('request_permission -> %s\n  %s' % (decision, json.dumps(params, ensure_ascii=False)[:2000]),
                  flush=True)
        elif method and 'id' in msg:
            rpc.send({'id': msg['id'], 'error': {'code': -32601, 'message': 'unsupported by spike'}})
        elif method == 'session/update':
            update = (msg.get('params') or {}).get('update') or {}
            kind = update.get('sessionUpdate')
            if kind in ('tool_call', 'tool_call_update', 'current_mode_update'):
                print('update', kind, json.dumps(update, ensure_ascii=False)[:500], flush=True)
    rpc.proc.terminate()
    print('permission requests seen:', len(seen), 'session:', session_id)
    print('acp log:', log_path)
    return 0


if __name__ == '__main__':
    sys.exit(main())
