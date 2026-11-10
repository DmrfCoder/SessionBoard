#!/usr/bin/env python3
"""Claude Code Hook entry inside this project's runtime release.

Posts the host's Hook payload to the loopback board and relays the board's Hook
output (none in P1). Any failure is silent for the host: the original Claude
conversation never depends on the board being up.
"""
import http.client
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path(os.environ.get('BOARD_DATA_DIR') or Path.home() / '.codex/session-board-ui')
MAX_INPUT = 2 * 1024 * 1024


def main():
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
        client = http.client.HTTPConnection('127.0.0.1', int(os.environ.get('BOARD_PORT', '50544')), timeout=5)
        try:
            client.request('POST', '/internal/claude-hooks', body=json.dumps(payload, ensure_ascii=False).encode(),
                           headers={'Content-Type': 'application/json', 'X-Board-Token': token})
            response = client.getresponse()
            value = json.loads(response.read(MAX_INPUT + 1))
        finally:
            client.close()
        if response.status == 200 and isinstance(value.get('output'), dict):
            print(json.dumps(value['output'], ensure_ascii=False))
    except Exception as exc:
        print(f'SessionBoard observation unavailable: {type(exc).__name__}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
