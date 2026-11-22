#!/usr/bin/env python3
"""Drive one `claude -p` turn over the stream-json control protocol and answer its permission prompts.

This is the protocol the Agent SDK's `canUseTool` uses: with `--input-format stream-json` and
`--permission-prompt-tool stdio`, Claude Code writes a `control_request` (subtype `can_use_tool`) to
stdout for every tool call that needs approval and waits for a `control_response` on stdin.

Standard library only. Every line sent and received is appended to --log as JSONL with a timestamp.

Examples (run from an empty folder under $TMPDIR, with the board's environment variables cleared):
  claude_stdio_permission.py --prompt 'Run the command: python3 -c "print(42)"' --decide allow
  claude_stdio_permission.py --prompt '...' --mode acceptEdits --decide deny --message 'not now'
  claude_stdio_permission.py --prompt '...' --decide always            # allow + echo suggestions for this session
  claude_stdio_permission.py --prompt '...' --decide allow --delay 900 # answer after 15 minutes
  claude_stdio_permission.py --prompt '...' --decide never --interrupt-after 20
  claude_stdio_permission.py --prompt '...' --decide never --crash-after 15   # simulate the board dying
  claude_stdio_permission.py --resume <id> [--fork --session-id <uuid>] --prompt '...'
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
import uuid

BOARD_PLUGIN = 'session-board-claude@session-board-local'


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--prompt', required=True)
    p.add_argument('--cwd', default=os.getcwd())
    p.add_argument('--claude', default='claude')
    p.add_argument('--model', default='haiku')
    p.add_argument('--mode', default='default',
                   help='--permission-mode: default(=manual) | acceptEdits | plan | dontAsk | auto | bypassPermissions')
    p.add_argument('--decide', default='allow',
                   help='comma list consumed per request, last one repeats: '
                        'allow | always | deny | deny-interrupt | never')
    p.add_argument('--message', default='看板用户拒绝了这个操作。不要重试，直接结束本轮并说明。',
                   help='deny message shown to the model')
    p.add_argument('--delay', type=float, default=0.0, help='seconds to wait before answering each request')
    p.add_argument('--interrupt-after', type=float, default=None,
                   help='send an interrupt control_request this many seconds after a request arrives')
    p.add_argument('--crash-after', type=float, default=None,
                   help='exit abruptly (no answer) this many seconds after a request arrives')
    p.add_argument('--resume', default=None)
    p.add_argument('--fork', action='store_true', help='with --resume: --fork-session')
    p.add_argument('--session-id', default=None)
    p.add_argument('--keep-plugin', action='store_true', help='do not disable the board plugin for this run')
    p.add_argument('--extra-settings', default=None, help='JSON merged into --settings')
    p.add_argument('--timeout', type=float, default=3600.0, help='overall run limit in seconds')
    p.add_argument('--log', default=None, help='JSONL transcript of the wire (default: ./wire-<time>.jsonl)')
    return p.parse_args(argv)


def build_command(args):
    settings = {} if args.keep_plugin else {'enabledPlugins': {BOARD_PLUGIN: False}}
    if args.extra_settings:
        settings.update(json.loads(args.extra_settings))
    cmd = [args.claude, '-p',
           '--input-format', 'stream-json',
           '--output-format', 'stream-json',
           '--verbose',
           '--permission-prompt-tool', 'stdio',
           '--permission-mode', args.mode,
           '--model', args.model]
    if args.resume:
        cmd += ['--resume', args.resume]
        if args.fork:
            cmd += ['--fork-session']
    if args.session_id:
        cmd += ['--session-id', args.session_id]
    if settings:
        cmd += ['--settings', json.dumps(settings, ensure_ascii=False)]
    return cmd


class Wire:
    def __init__(self, proc, log_path):
        self.proc = proc
        self.log = open(log_path, 'a', encoding='utf-8')
        self.inbox = queue.Queue()
        self.lock = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()

    def _write_log(self, direction, payload):
        with self.lock:
            self.log.write(json.dumps({'t': round(time.time(), 3), 'dir': direction, 'msg': payload},
                                      ensure_ascii=False) + '\n')
            self.log.flush()

    def _read(self):
        for raw in self.proc.stdout:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                msg = {'_raw': line[:2000]}
            self._write_log('in', msg)
            self.inbox.put(msg)
        self.inbox.put(None)

    def _read_err(self):
        for raw in self.proc.stderr:
            self._write_log('stderr', raw.rstrip('\n')[:2000])

    def send(self, msg):
        self._write_log('out', msg)
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + '\n')
        self.proc.stdin.flush()


def decision_for(kind, request, message):
    tool_input = request.get('input') or {}
    if kind == 'allow':
        if request.get('tool_name') == 'AskUserQuestion':
            answers = {}
            for q in tool_input.get('questions') or []:
                opts = q.get('options') or []
                answers[q.get('question', '')] = opts[0]['label'] if opts else '确认'
            return {'behavior': 'allow', 'updatedInput': dict(tool_input, answers=answers)}
        return {'behavior': 'allow', 'updatedInput': tool_input}
    if kind == 'always':
        updates = []
        for s in request.get('permission_suggestions') or []:
            s = dict(s)
            s['destination'] = 'session'  # never write the person's settings files from a spike
            updates.append(s)
        return {'behavior': 'allow', 'updatedInput': tool_input, 'updatedPermissions': updates}
    if kind == 'deny':
        return {'behavior': 'deny', 'message': message}
    if kind == 'deny-interrupt':
        return {'behavior': 'deny', 'message': message, 'interrupt': True}
    raise ValueError(kind)


def main(argv=None):
    args = parse_args(argv)
    plan = [x.strip() for x in args.decide.split(',') if x.strip()]
    log_path = args.log or str(Path(args.cwd) / ('wire-%d.jsonl' % time.time()))
    cmd = build_command(args)
    print('command:', ' '.join(cmd[:-2] if '--settings' in cmd else cmd), flush=True)
    proc = subprocess.Popen(cmd, cwd=args.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, bufsize=1, encoding='utf-8',
                            errors='replace', start_new_session=True)
    with open(Path(log_path).with_suffix('.pid'), 'w') as fh:
        fh.write(str(proc.pid))
    wire = Wire(proc, log_path)
    init_id = 'init-' + uuid.uuid4().hex[:8]
    wire.send({'type': 'control_request', 'request_id': init_id, 'request': {'subtype': 'initialize'}})
    init_deadline = time.monotonic() + 60
    while time.monotonic() < init_deadline:
        try:
            msg = wire.inbox.get(timeout=0.5)
        except queue.Empty:
            continue
        if msg is None:
            print('claude exited before answering initialize; see', log_path)
            return 1
        resp = msg.get('response') or {}
        if msg.get('type') == 'control_response' and resp.get('request_id') == init_id:
            body = resp.get('response') or {}
            print('initialize:', resp.get('subtype'), 'permission mode =', body.get('current_permission_mode'),
                  'pending =', body.get('pending_permission_requests'), flush=True)
            break
    wire.send({'type': 'user', 'session_id': '', 'parent_tool_use_id': None,
               'message': {'role': 'user', 'content': [{'type': 'text', 'text': args.prompt}]}})

    pending = {}          # request_id -> {'request', 'arrived', 'decision', 'answer_at'}
    summary = {'requests': [], 'cancels': [], 'result': None, 'session_id': None, 'keep_alive': 0}
    deadline = time.monotonic() + args.timeout
    interrupted = False
    while time.monotonic() < deadline:
        now = time.monotonic()
        for rid, item in list(pending.items()):
            if args.crash_after is not None and now - item['arrived'] >= args.crash_after:
                print('simulating a board crash: exiting without answering %s (claude pid %d)' % (rid, proc.pid),
                      flush=True)
                os._exit(9)
            if (args.interrupt_after is not None and not interrupted
                    and now - item['arrived'] >= args.interrupt_after):
                interrupted = True
                wire.send({'type': 'control_request', 'request_id': 'int-' + uuid.uuid4().hex[:8],
                           'request': {'subtype': 'interrupt'}})
            if item['decision'] != 'never' and now >= item['answer_at']:
                body = decision_for(item['decision'], item['request'], args.message)
                wire.send({'type': 'control_response',
                           'response': {'subtype': 'success', 'request_id': rid, 'response': body}})
                pending.pop(rid)
        try:
            msg = wire.inbox.get(timeout=0.5)
        except queue.Empty:
            continue
        if msg is None:
            break
        kind = msg.get('type')
        if msg.get('session_id') and not summary['session_id']:
            summary['session_id'] = msg['session_id']
        if kind == 'keep_alive':
            summary['keep_alive'] += 1
        elif kind == 'control_request' and (msg.get('request') or {}).get('subtype') == 'can_use_tool':
            req = msg['request']
            decision = plan[min(len(summary['requests']), len(plan) - 1)] if plan else 'allow'
            pending[msg['request_id']] = {'request': req, 'arrived': time.monotonic(), 'decision': decision,
                                          'answer_at': time.monotonic() + args.delay}
            summary['requests'].append({'request_id': msg['request_id'], 'tool_name': req.get('tool_name'),
                                        'input': req.get('input'), 'decision': decision,
                                        'fields': sorted(req.keys()),
                                        'permission_suggestions': req.get('permission_suggestions'),
                                        'decision_reason': req.get('decision_reason'),
                                        'title': req.get('title'), 'description': req.get('description')})
            print('can_use_tool %s %s -> %s (after %.0fs)' % (req.get('tool_name'),
                  json.dumps(req.get('input'), ensure_ascii=False)[:200], decision, args.delay), flush=True)
        elif kind == 'control_cancel_request':
            summary['cancels'].append(msg)
            pending.pop(msg.get('request_id'), None)
            print('control_cancel_request', msg.get('request_id'), flush=True)
        elif kind == 'control_request':
            # Any other request from the CLI gets an error so it never hangs on us.
            wire.send({'type': 'control_response',
                       'response': {'subtype': 'error', 'request_id': msg.get('request_id'),
                                    'error': 'unsupported by spike'}})
        elif kind == 'result':
            summary['result'] = {k: msg.get(k) for k in ('subtype', 'is_error', 'stop_reason', 'result',
                                                         'permission_denials', 'num_turns', 'session_id',
                                                         'deferred_tool_use')}
            print('result:', json.dumps(summary['result'], ensure_ascii=False)[:1500], flush=True)
            break
    try:
        proc.stdin.close()
    except OSError:
        pass
    try:
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()
    summary['returncode'] = proc.returncode
    print('summary:', json.dumps(summary, ensure_ascii=False, indent=1)[:6000])
    print('wire log:', log_path)
    return 0


if __name__ == '__main__':
    sys.exit(main())
