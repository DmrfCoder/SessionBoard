"""Stable Claude Hook client: run this installation's current runtime only.

Never blocks or fails the original Claude conversation: every error exits 0
with no output, so the host proceeds exactly as without the board.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

DATA = Path.home() / '.codex/session-board-ui'


def main():
    try:
        if (DATA / 'service-disabled.json').is_file():
            return 0
        location = json.loads((DATA / 'runtime-location.json').read_text())
        root = Path(location['root']).resolve()
        if (DATA / 'runtime/releases').resolve() not in root.parents:
            raise ValueError('invalid independent board runtime')
        env = dict(os.environ)
        env.update(BOARD_DATA_DIR=str(DATA))
        result = subprocess.run([sys.executable, '-B', str(root / 'scripts/claude_hook.py')],
                                input=sys.stdin.buffer.read(), capture_output=True, env=env, timeout=8)
        if result.returncode == 0 and result.stdout.strip():
            output = json.loads(result.stdout)
            if isinstance(output, dict):
                sys.stdout.buffer.write(result.stdout)
        if result.stderr:
            sys.stderr.buffer.write(result.stderr[-2000:])
    except Exception as exc:
        print('SessionBoard observation unavailable: ' + type(exc).__name__, file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
