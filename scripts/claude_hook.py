#!/usr/bin/env python3
"""Claude Code Hook entry inside this project's runtime release.

Posts the host's Hook payload to the loopback board and relays the board's Hook
output. When the board answers with a wait ticket (standby, remote approval or
remote answer) this process polls the ticket and holds the host only while it
polls. Any failure is silent for the host: the original Claude conversation
never depends on the board being up.
"""
import http.client
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path(os.environ.get('BOARD_DATA_DIR') or Path.home() / '.codex/session-board-ui')
MAX_INPUT = 2 * 1024 * 1024
MAX_WAIT = 61 * 60          # standby is capped at 60 minutes by the board
POLL_INTERVAL = 1.0
UNREACHABLE_GRACE = 10      # stop holding the host if the board vanishes


def post(path, payload, token, timeout=5):
    client = http.client.HTTPConnection('127.0.0.1', int(os.environ.get('BOARD_PORT', '50544')), timeout=timeout)
    try:
        client.request('POST', path, body=json.dumps(payload, ensure_ascii=False).encode(),
                       headers={'Content-Type': 'application/json', 'X-Board-Token': token})
        response = client.getresponse()
        value = json.loads(response.read(MAX_INPUT + 1))
        if response.status != 200:
            raise RuntimeError('board answered HTTP ' + str(response.status))
        return value
    finally:
        client.close()


def wait_for(ticket, token, parent):
    """Poll one ticket. Returns the Hook output or None (host proceeds normally)."""
    deadline = time.monotonic() + MAX_WAIT
    last_ok = time.monotonic()
    while time.monotonic() < deadline:
        if os.getppid() != parent:
            return None  # our Hook client was stopped: never claim anything afterwards
        try:
            value = post('/internal/claude-hooks/wait', {'ticket': ticket}, token)
            last_ok = time.monotonic()
        except Exception:
            if time.monotonic() - last_ok > UNREACHABLE_GRACE:
                return None
            time.sleep(POLL_INTERVAL)
            continue
        if value.get('done'):
            return value.get('output') if isinstance(value.get('output'), dict) else None
        time.sleep(POLL_INTERVAL)
    return None


def main():
    parent = os.getppid()
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    try:
        if len(raw) > MAX_INPUT:
            raise ValueError('Hook input too large')
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError('Hook input must be an object')
        from service_control import ensure_server
        if not ensure_server(root=ROOT, data_dir=DATA_DIR, timeout=1):
            return 0
        token = (DATA_DIR / 'token').read_text().strip()
        value = post('/internal/claude-hooks', payload, token)
        output = value.get('output') if isinstance(value.get('output'), dict) else None
        wait = value.get('wait')
        if output is None and isinstance(wait, dict) and isinstance(wait.get('ticket'), str):
            output = wait_for(wait['ticket'], token, parent)
        if output is not None and os.getppid() == parent:
            sys.stdout.write(json.dumps(output, ensure_ascii=False))
            sys.stdout.flush()
    except Exception as exc:
        print(f'SessionBoard observation unavailable: {type(exc).__name__}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
