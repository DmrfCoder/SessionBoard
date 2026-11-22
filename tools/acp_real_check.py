#!/usr/bin/env python3
"""Real-host check of AcpTurnRunner against the installed `agy acp` (agent-rules.md section 4).

Not part of `make test`. Runs only with TATAI_REAL_HOST_TESTS=1, outside the
isolated harness, after clearing the board's variables:

    env -u SESSION_BOARD_CLI_RUNNER -u SESSION_BOARD_ROOT_SESSION -u BOARD_DATA_DIR -u BOARD_PORT \
        -u PLUGIN_DATA -u CLAUDECODE -u CLAUDE_CODE_ENTRYPOINT -u CLAUDE_EFFORT \
        TATAI_REAL_HOST_TESTS=1 python3 tools/acp_real_check.py [--steps ask_allow,ask_stop,...]

Each step is one real model turn with a one-sentence prompt on the cheapest
model, in one new empty directory under $TMPDIR. The first step creates the
session; later steps resume it, so the board's Antigravity plugin (which cannot
be disabled for a single agy process) records one conversation, not five.
Prints a JSON summary with every session id. Writes only inside that directory.
"""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'scripts'))
sys.path.insert(0, str(REPO))

import antigravity_launch  # noqa: E402

from tatai.core.approvals import ApprovalStore  # noqa: E402
from tatai.hosts.antigravity import acp  # noqa: E402

MODEL = 'gemini-3.8-flash-low'
BOARD_VARIABLES = ('SESSION_BOARD_CLI_RUNNER', 'SESSION_BOARD_ROOT_SESSION', 'BOARD_DATA_DIR', 'BOARD_PORT',
                   'PLUGIN_DATA', 'CLAUDECODE', 'CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_EFFORT', 'CLAUDE_PID')
# name: (tier, prompt, decision for every ticket or None, expectation)
STEPS = {
    'ask_allow': ('ask', '运行命令 python3 -c "print(42)"，然后告诉我输出。', 'allow_once',
                  {'status': 'completed', 'min_tickets': 1}),
    'ask_stop': ('ask', '运行命令 python3 -c "print(43)"，然后告诉我输出。', 'deny_and_stop',
                 {'status': 'failed', 'stopped': True, 'min_tickets': 1}),
    'auto_edit_write': ('auto_edit', '用文件写入工具在当前目录创建文件 b.txt，内容为 hi。不要运行任何命令。', 'deny',
                        {'status': 'completed', 'max_tickets': 0, 'file': 'b.txt'}),
    'auto_edit_command': ('auto_edit', '运行命令 python3 -c "print(44)"，然后告诉我输出。', 'deny',
                          {'status': 'completed', 'min_tickets': 1}),
    'turbo': ('turbo', '运行命令 python3 -c "print(47)"，然后告诉我输出。', 'deny',
              {'status': 'completed', 'max_tickets': 0}),
}
DEFAULT_STEPS = ('ask_allow', 'ask_stop', 'auto_edit_write', 'auto_edit_command', 'turbo')


def clean_env():
    env = {k: v for k, v in os.environ.items()
           if k not in BOARD_VARIABLES and not k.startswith(('CLAUDE_CODE_', 'CLAUDE_AGENT_SDK_', 'ANTIGRAVITY_'))}
    env.setdefault('LANG', 'en_US.UTF-8')
    return env


def run_step(name, workdir, store, session_id, agy, trace_path):
    tier, prompt, decision, expect = STEPS[name]
    done = threading.Event()
    changes, opened = [], []

    def on_event(event):
        if event['type'] == 'approval.created':
            opened.append(event['ticket'])
            threading.Timer(1.0, lambda: store.decide(event['ticket']['id'], decision,
                                                      decided_by={'via': 'local'})).start()
    unsubscribe = store.subscribe(on_event)

    def trace(direction, msg):
        with open(trace_path, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps({'t': round(time.time(), 3), 'step': name, 'dir': direction, 'msg': msg},
                                ensure_ascii=False) + '\n')

    def on_change(_sid, **vals):
        changes.append(vals)
        if vals.get('status') in ('completed', 'failed'):
            done.set()

    runner = acp.AcpTurnRunner(
        root_session_id='real-check', cwd=str(workdir), prompt=prompt, tier=tier, target_native_id=session_id,
        model=MODEL, effort='low' if name == 'ask_allow' else None, agy_bin=agy, env=clean_env(),
        store=store, on_change=on_change, trace=trace, setup_timeout=120, cancel_grace=10, exit_grace=5,
    )
    t0 = time.monotonic()
    runner.start()
    finished = done.wait(600)
    if not finished:
        runner.interrupt()
        done.wait(30)
    unsubscribe()
    final = changes[-1] if changes else {}
    problems = []
    if final.get('status') != expect['status']:
        problems.append('status %s != %s' % (final.get('status'), expect['status']))
    if expect.get('stopped') and not final.get('stopped'):
        problems.append('not stopped')
    if len(opened) < expect.get('min_tickets', 0):
        problems.append('expected a ticket')
    if 'max_tickets' in expect and len(opened) > expect['max_tickets']:
        problems.append('unexpected ticket')
    if expect.get('file') and not (Path(runner.real_cwd or workdir) / expect['file']).is_file():
        problems.append('file %s missing' % expect['file'])
    return runner, {
        'step': name, 'tier': tier, 'ok': not problems, 'problems': problems,
        'seconds': round(time.monotonic() - t0, 1), 'session_id': runner.native_session_id,
        'resumed': runner.resumed, 'status': final.get('status'), 'error': final.get('error'),
        'stop_reason': runner.stop_reason, 'mode': runner.session_mode, 'model': runner.detected_model,
        'effort_applied': runner.effort_applied, 'text': runner.latest_text[:300], 'usage': runner.usage,
        'tickets': [{'kind': t['kind'], 'tool': t['tool'], 'title': t['title'], 'options': t['options'],
                     'final': (store.get(t['id']) or {}).get('state'),
                     'delivery': (store.get(t['id']) or {}).get('delivery')} for t in opened],
        'auto_approvals': runner.auto_approvals, 'notes': runner.notes, 'protocol_errors': runner.protocol_errors,
        'returncode': runner.returncode,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--steps', default=','.join(DEFAULT_STEPS))
    parser.add_argument('--session', default=None, help='resume this conversation instead of creating one')
    parser.add_argument('--workdir', default=None, help='reuse a directory this script created earlier')
    args = parser.parse_args(argv)
    if os.environ.get('TATAI_REAL_HOST_TESTS') != '1':
        print('refusing: set TATAI_REAL_HOST_TESTS=1 (real model calls; see agent-rules.md section 4)')
        return 2
    leaked = [k for k in BOARD_VARIABLES if k in os.environ]
    if leaked:
        print('refusing: clear the board variables first: ' + ', '.join(leaked))
        return 2
    steps = [s.strip() for s in args.steps.split(',') if s.strip()]
    unknown = [s for s in steps if s not in STEPS]
    if unknown or len(steps) > 6:
        print('unknown steps or more than 6 model calls: %s' % steps)
        return 2
    agy = antigravity_launch.resolve_agy()
    if not agy:
        print('agy not found')
        return 2
    if args.workdir:
        workdir = Path(args.workdir)
        if not workdir.name.startswith('tatai-acp-check-') or not workdir.is_dir():
            print('refusing: --workdir must be a directory this script created')
            return 2
    else:
        workdir = Path(tempfile.mkdtemp(prefix='tatai-acp-check-', dir=os.environ.get('TMPDIR') or '/tmp'))
    meta = workdir.parent / (workdir.name + '-meta')
    meta.mkdir(exist_ok=True)
    store = ApprovalStore(meta / 'approvals.json')
    session_id = args.session
    results = []
    for name in steps:
        runner, result = run_step(name, workdir, store, session_id, agy, meta / 'acp-trace.jsonl')
        results.append(result)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        session_id = runner.native_session_id or session_id
    print(json.dumps({'workdir': str(workdir), 'meta': str(meta), 'session_ids': sorted(
        {r['session_id'] for r in results if r['session_id']}), 'all_ok': all(r['ok'] for r in results)},
        ensure_ascii=False))
    return 0 if all(r['ok'] for r in results) else 1


if __name__ == '__main__':
    sys.exit(main())
