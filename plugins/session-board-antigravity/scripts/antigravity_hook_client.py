"""Stable Antigravity Hook client: run this installation's current runtime only.

Antigravity expects strict ProtoJSON on stdout for every Hook exit. Every error,
timeout, or host signal emits the safe pass-through JSON (`{"decision":"allow"}`
for PreToolUse/Stop, `{}` otherwise) and exits 0 so the original host session
proceeds normally without interruption.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

DATA = Path.home() / '.codex/session-board-ui'
LONG_EVENTS = {'PreToolUse'}
DECISION_EVENTS = {'Stop', 'PreToolUse'}
LONG_TIMEOUT = 62 * 60
SHORT_TIMEOUT = 8
PARENT_CHECK_INTERVAL = 0.2


def arg_event(argv):
    for index, item in enumerate(argv):
        if item == '--event' and index + 1 < len(argv):
            return argv[index + 1]
    return None


def default_bytes(event_name):
    return b'{"decision":"allow"}' if event_name in DECISION_EVENTS else b'{}'


def resolve_event(raw, explicit):
    if explicit:
        return explicit
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and isinstance(parsed.get('hookEventName'), str):
            return parsed['hookEventName']
    except ValueError:
        pass
    return None


def budget(event_name, raw):
    if event_name == 'PreToolUse':
        try:
            parsed = json.loads(raw)
            tool = ((parsed.get('toolCall') or {}).get('name') or '') if isinstance(parsed, dict) else ''
            if tool == 'ask_question':
                return LONG_TIMEOUT
        except ValueError:
            pass
        return SHORT_TIMEOUT
    return SHORT_TIMEOUT


def emit(data):
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def main():
    parent = os.getppid()
    explicit = arg_event(sys.argv[1:])
    event_name = explicit
    child = None
    emitted = False

    def stop(_signum, _frame):
        if child and child.poll() is None:
            child.kill()
        if not emitted:
            emit(default_bytes(event_name))
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        raw = sys.stdin.buffer.read()
        event_name = resolve_event(raw, explicit)
        if (DATA / 'service-disabled.json').is_file() or os.getppid() != parent:
            emit(default_bytes(event_name))
            emitted = True
            return 0
        location = json.loads((DATA / 'runtime-location.json').read_text())
        root = Path(location['root']).resolve()
        if (DATA / 'runtime/releases').resolve() not in root.parents:
            raise ValueError('invalid independent board runtime')
        env = dict(os.environ)
        env.update(BOARD_DATA_DIR=str(DATA))
        command = [sys.executable, '-B', str(root / 'scripts/antigravity_hook.py')]
        if event_name:
            command += ['--event', event_name]
        child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=env)
        deadline = time.monotonic() + budget(event_name, raw)
        pending_input = raw
        while True:
            remaining = deadline - time.monotonic()
            if os.getppid() != parent or remaining <= 0:
                child.kill()
                child.communicate()
                emit(default_bytes(event_name))
                emitted = True
                return 0
            try:
                stdout, stderr = child.communicate(pending_input, timeout=min(PARENT_CHECK_INTERVAL, remaining))
                break
            except subprocess.TimeoutExpired:
                pending_input = None
        if os.getppid() != parent:
            emit(default_bytes(event_name))
            emitted = True
            return 0
        if child.returncode == 0 and stdout.strip():
            output = json.loads(stdout)
            if isinstance(output, dict):
                emit(stdout.strip())
                emitted = True
        if not emitted:
            emit(default_bytes(event_name))
            emitted = True
        if stderr:
            sys.stderr.buffer.write(stderr[-2000:])
    except Exception as exc:
        if not emitted:
            emit(default_bytes(event_name))
            emitted = True
        print('SessionBoard Antigravity observation unavailable: ' + type(exc).__name__, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
