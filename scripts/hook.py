#!/usr/bin/env python3
"""Report this project's host Hooks to its independent local service."""
import json
import os
from pathlib import Path
import sys
from urllib import request

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path(os.environ.get('BOARD_DATA_DIR') or Path.home() / '.codex/session-board-ui')
BASE = 'http://127.0.0.1:' + os.environ.get('BOARD_PORT', '50544')
EVENTS = {'SessionStart', 'UserPromptSubmit', 'PreToolUse', 'Stop', 'Interrupt'}


def main():
    try:
        event = json.load(sys.stdin)
        if not isinstance(event, dict) or event.get('hook_event_name') not in EVENTS:
            return
        # Passive monitoring must not intercept child agents or background jobs.
        source = event.get('source')
        if event.get('thread_source') == 'subagent' or isinstance(source, dict) and 'subagent' in source:
            return
        if os.environ.get('SESSION_BOARD_CLI_RUNNER') == '1':
            event['cli_runner'] = True
        if os.environ.get('SESSION_BOARD_ROOT_SESSION'):
            event.setdefault('root_session_id', os.environ['SESSION_BOARD_ROOT_SESSION'])
        from service_control import ensure_server
        if not ensure_server(root=ROOT, data_dir=DATA_DIR, timeout=1):
            return
        token = (DATA_DIR / 'token').read_text().strip()
        req = request.Request(BASE + '/internal/board-hooks',
            data=json.dumps(event, ensure_ascii=False).encode(),
            headers={'Content-Type': 'application/json', 'X-Board-Token': token}, method='POST')
        with request.urlopen(req, timeout=1.5) as response:
            result = json.load(response)
        if result.get('output'):
            print(json.dumps(result['output'], ensure_ascii=False))
    except Exception as exc:
        # A missing board is never a prerequisite for the original conversation.
        print(f'SessionBoard observation unavailable: {type(exc).__name__}', file=sys.stderr)


if __name__ == '__main__':
    main()
