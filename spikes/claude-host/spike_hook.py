#!/usr/bin/env python3
"""Spike-only Claude Code hook: record events, optionally act per control.json.

Usage: spike_hook.py [source]   (source = "project" | "plugin"; default "project")

Only sessions whose cwd is inside this spike folder are recorded or acted on;
every other session gets an immediate no-op so the user-level test plugin never
touches unrelated work.

control.json (all keys optional):
  {"act_source": "plugin",                     # only this source may act
   "stop_plan": [{"hold": 120, "inject_after": 20, "text": "..."}, {}, ...],
                                               # consumed one entry per Stop
   "stop_inject": ["text", ...],               # legacy: block Stop with text
   "permission": "allow" | "deny",             # PermissionRequest decision
   "permission_tools": ["Bash"],               # limit decision to these tools
   "ask_answers": {"question": "answer"},      # AskUserQuestion answers by question
   "ask_answer": "label"}                      # fallback answer for every question
"""
import json
import os
import signal
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG = HERE / 'log' / 'events.jsonl'
CONTROL = HERE / 'control.json'
SOURCE = sys.argv[1] if len(sys.argv) > 1 else 'project'


def write_log(record):
    LOG.parent.mkdir(exist_ok=True)
    with LOG.open('a', encoding='utf-8') as fh:
        fh.write(json.dumps({'at': time.time(), 'source': SOURCE, 'pid': os.getpid(), **record},
                            ensure_ascii=False) + '\n')


def read_control():
    try:
        return json.loads(CONTROL.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def save_control(control):
    CONTROL.write_text(json.dumps(control, ensure_ascii=False, indent=1), encoding='utf-8')


def hold(entry):
    """Simulate the board's standby window; return a block reason or None."""
    seconds = float(entry.get('hold') or 0)
    inject_after = entry.get('inject_after')
    started = time.time()
    write_log({'event': 'hold_start', 'hold': seconds, 'inject_after': inject_after})
    while time.time() - started < seconds:
        if inject_after is not None and time.time() - started >= float(inject_after):
            write_log({'event': 'hold_end', 'reason': 'inject', 'waited': time.time() - started})
            return entry.get('text') or '看板待命追问'
        time.sleep(0.5)
    write_log({'event': 'hold_end', 'reason': 'timeout', 'waited': time.time() - started})
    return None


def on_term(signum, _frame):
    write_log({'event': 'hook_signal', 'signal': signum})
    sys.exit(0)


def main():
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except ValueError:
        return
    cwd = payload.get('cwd') or ''
    scope = HERE.parent  # the spikes/ folder
    if not (cwd == str(scope) or cwd.startswith(str(scope) + os.sep)):
        return
    control = read_control()
    if payload.get('session_id') in (control.get('ignore_sessions') or []):
        return
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGHUP, on_term)
    may_act = control.get('act_source', SOURCE) == SOURCE
    event = payload.get('hook_event_name')
    tool = payload.get('tool_name')
    write_log({'event': event, 'payload': payload})
    out = None
    if not may_act:
        pass
    elif event == 'Stop' and control.get('stop_plan'):
        entry = control['stop_plan'].pop(0) or {}
        save_control(control)
        reason = hold(entry) if entry.get('hold') else entry.get('text')
        if reason:
            out = {'decision': 'block', 'reason': reason}
    elif event == 'Stop' and control.get('stop_inject'):
        text = control['stop_inject'].pop(0)
        save_control(control)
        out = {'decision': 'block', 'reason': text}
    elif (event == 'PermissionRequest' and control.get('permission') in ('allow', 'deny')
          and (not control.get('permission_tools') or tool in control['permission_tools'])):
        decision = {'behavior': control['permission']}
        if control['permission'] == 'deny':
            decision['message'] = 'Denied by SessionBoard spike'
        out = {'hookSpecificOutput': {'hookEventName': 'PermissionRequest', 'decision': decision}}
    elif event == 'PreToolUse' and tool == 'AskUserQuestion' and (control.get('ask_answers') or control.get('ask_answer')):
        tool_input = dict(payload.get('tool_input') or {})
        mapping = control.get('ask_answers') or {}
        answers = {}
        for q in tool_input.get('questions') or []:
            text = q.get('question')
            answer = mapping.get(text, control.get('ask_answer'))
            if answer is not None:
                answers[text] = answer
        tool_input['answers'] = answers
        out = {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'allow',
                                      'updatedInput': tool_input}}
    if out is not None:
        write_log({'event': event + ':output', 'output': out})
        print(json.dumps(out, ensure_ascii=False))


if __name__ == '__main__':
    main()
