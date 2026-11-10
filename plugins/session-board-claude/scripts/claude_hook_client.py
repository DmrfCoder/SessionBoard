"""Stable Claude Hook client: run this installation's current runtime only.

Never blocks or fails the original Claude conversation: every error exits 0
with no output, so the host proceeds exactly as without the board. Only events
that can hold the host on the person's explicit choice (standby after a turn,
away-mode approvals and answers) get a long time budget; everything else is
capped at a few seconds. If Claude stops this Hook (stop button, new input),
the runtime child is terminated at once so it can never claim work afterwards.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

DATA = Path.home() / '.codex/session-board-ui'
LONG_EVENTS = {'Stop', 'PermissionRequest'}
LONG_TIMEOUT = 62 * 60
SHORT_TIMEOUT = 8


def budget(raw):
    try:
        event = json.loads(raw)
    except ValueError:
        return SHORT_TIMEOUT
    name = event.get('hook_event_name') if isinstance(event, dict) else None
    if name in LONG_EVENTS or (name == 'PreToolUse' and event.get('tool_name') == 'AskUserQuestion'):
        return LONG_TIMEOUT
    return SHORT_TIMEOUT


def main():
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
        env = dict(os.environ)
        env.update(BOARD_DATA_DIR=str(DATA))
        child = subprocess.Popen([sys.executable, '-B', str(root / 'scripts/claude_hook.py')],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        try:
            stdout, stderr = child.communicate(raw, timeout=budget(raw))
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate()
            return 0
        if child.returncode == 0 and stdout.strip():
            output = json.loads(stdout)
            if isinstance(output, dict):
                sys.stdout.buffer.write(stdout)
        if stderr:
            sys.stderr.buffer.write(stderr[-2000:])
    except Exception as exc:
        print('SessionBoard observation unavailable: ' + type(exc).__name__, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
