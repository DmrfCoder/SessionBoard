#!/usr/bin/env python3
"""Spike Claude Code hook that gates tool calls on a decision file. Standard library only.

  hook_gate.py pretool-defer   STATE_DIR          PreToolUse: no decision yet -> "defer" (ends the -p run,
                                                  resumable later); decision present -> allow / deny
  hook_gate.py permission-wait STATE_DIR SECONDS  PermissionRequest: hold, polling for a decision, up to SECONDS;
                                                  nothing decided -> no output (the host decides: deny in -p)

STATE_DIR/decision holds "allow", "deny" or "deny:<message>". Every payload received and every output sent is
appended to STATE_DIR/hook-log.jsonl.
"""
import json
import os
from pathlib import Path
import sys
import time


def log(state, record):
    with open(state / 'hook-log.jsonl', 'a', encoding='utf-8') as fh:
        fh.write(json.dumps(dict(record, t=round(time.time(), 3), pid=os.getpid()), ensure_ascii=False) + '\n')


def read_decision(state):
    try:
        text = (state / 'decision').read_text(encoding='utf-8').strip()
    except OSError:
        return None, None
    if text == 'allow':
        return 'allow', None
    if text.startswith('deny'):
        return 'deny', text.partition(':')[2] or '看板用户拒绝了这个操作'
    return None, None


def emit(state, output):
    log(state, {'out': output})
    sys.stdout.write(json.dumps(output, ensure_ascii=False))
    sys.stdout.flush()


def main():
    if len(sys.argv) < 3 or sys.argv[1] in ('-h', '--help'):
        print(__doc__)
        return 0
    mode, state = sys.argv[1], Path(sys.argv[2])
    state.mkdir(parents=True, exist_ok=True)
    payload = json.loads(sys.stdin.read() or '{}')
    log(state, {'mode': mode, 'in': payload})
    if mode == 'pretool-defer':
        decision, message = read_decision(state)
        if decision is None:
            emit(state, {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'defer',
                                                'permissionDecisionReason': '等待看板审批'}})
        elif decision == 'allow':
            emit(state, {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'allow'}})
        else:
            emit(state, {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                                'permissionDecisionReason': message}})
        return 0
    if mode == 'permission-wait':
        limit = float(sys.argv[3]) if len(sys.argv) > 3 else 300.0
        end = time.monotonic() + limit
        while time.monotonic() < end:
            decision, message = read_decision(state)
            if decision == 'allow':
                emit(state, {'hookSpecificOutput': {'hookEventName': 'PermissionRequest',
                                                    'decision': {'behavior': 'allow'}}})
                return 0
            if decision == 'deny':
                emit(state, {'hookSpecificOutput': {'hookEventName': 'PermissionRequest',
                                                    'decision': {'behavior': 'deny', 'message': message}}})
                return 0
            time.sleep(1)
        log(state, {'out': None, 'note': 'no decision within %.0fs' % limit})
        return 0
    raise SystemExit('unknown mode ' + mode)


if __name__ == '__main__':
    sys.exit(main())
