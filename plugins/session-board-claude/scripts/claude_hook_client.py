"""Stable Claude Hook client: run this installation's current runtime only.

Every error exits 0 so the host proceeds normally. The official async re-wake
mode relays exit 2 only for a marked board follow-up; its listener can live for
one day without holding the host. Other holding events keep their existing
budgets. If the host stops this Hook or exits, terminate its runtime child so
the listener cannot claim later work.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

DATA = Path.home() / '.codex/session-board-ui'
LONG_TIMEOUT = 62 * 60
SHORT_TIMEOUT = 10
REWAKE_TIMEOUT = 86405
REWAKE_EVENTS = {'Stop', 'StopFailure', 'SessionStart'}
BOARD_MARKER = '【看板追问】'
PARENT_CHECK_INTERVAL = 0.2


def budget(raw, rewake=False):
    try:
        event = json.loads(raw)
    except ValueError:
        return SHORT_TIMEOUT
    name = event.get('hook_event_name') if isinstance(event, dict) else None
    if rewake and name in REWAKE_EVENTS:
        return REWAKE_TIMEOUT
    if name == 'PreToolUse' and event.get('tool_name') == 'AskUserQuestion':
        return LONG_TIMEOUT
    return SHORT_TIMEOUT


def main():
    parent = os.getppid()
    rewake = '--rewake' in sys.argv[1:]
    child = None

    def stop(signum, _frame):
        if child and child.poll() is None:
            child.kill()
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        if (DATA / 'service-disabled.json').is_file():
            return 0
        location = json.loads((DATA / 'runtime-location.json').read_text())
        root = Path(location['root']).resolve()
        if (DATA / 'runtime/releases').resolve() not in root.parents:
            raise ValueError('invalid independent board runtime')
        raw = sys.stdin.buffer.read()
        if os.getppid() != parent:
            return 0
        env = dict(os.environ)
        env.update(BOARD_DATA_DIR=str(DATA))
        command = [sys.executable, '-B', str(root / 'scripts/claude_hook.py')]
        if rewake:
            command.append('--rewake')
        child = subprocess.Popen(command,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        deadline = time.monotonic() + budget(raw, rewake=rewake)
        pending_input = raw
        while True:
            remaining = deadline - time.monotonic()
            if os.getppid() != parent or remaining <= 0:
                child.kill()
                child.communicate()
                return 0
            try:
                stdout, stderr = child.communicate(pending_input, timeout=min(PARENT_CHECK_INTERVAL, remaining))
                break
            except subprocess.TimeoutExpired:
                pending_input = None
        if os.getppid() != parent:
            return 0
        if rewake:
            if child.returncode == 2 and not stdout and stderr.startswith(BOARD_MARKER.encode()):
                sys.stderr.buffer.write(stderr)
                sys.stderr.buffer.flush()
                return 2
            return 0
        if child.returncode == 0 and stdout.strip():
            output = json.loads(stdout)
            if isinstance(output, dict):
                sys.stdout.buffer.write(stdout)
        if stderr:
            sys.stderr.buffer.write(stderr[-2000:])
    except Exception as exc:
        if not rewake:
            print('SessionBoard observation unavailable: ' + type(exc).__name__, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
