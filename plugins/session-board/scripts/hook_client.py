"""Run only this project's Hook; observation failures never block the host."""
import json
import os
from pathlib import Path
import subprocess
import sys

DATA = Path.home() / '.codex/session-board-ui'
SHORT_TIMEOUT = 10


def diagnostic(message):
    print('SessionBoard observation unavailable: ' + message, file=sys.stderr)


def main():
    try:
        location = json.loads((DATA / 'runtime-location.json').read_text())
        root = Path(location['root']).resolve()
        if (DATA / 'runtime/releases').resolve() not in root.parents:
            raise ValueError('invalid independent board runtime')
        env = dict(os.environ)
        for name in ('CONTEXT_DATA_DIR', 'NATIVE_RELAY_DATA_DIR', 'CODEX_SESSION_BOARD_DATA'):
            env.pop(name, None)
        env.update(BOARD_DATA_DIR=str(DATA), PLUGIN_DATA=str(DATA))
        result = subprocess.run([sys.executable, '-B', str(root / 'scripts/hook.py')],
            input=sys.stdin.buffer.read(), capture_output=True, env=env, timeout=SHORT_TIMEOUT)
        if result.stderr:
            sys.stderr.buffer.write(result.stderr)
        if result.returncode:
            diagnostic('hook exited with status ' + str(result.returncode))
            return 0
        if result.stdout.strip():
            output = json.loads(result.stdout)
            if not isinstance(output, dict):
                raise ValueError('invalid board Hook response')
            # A valid guard belongs to this board's own preview turn. Preserve
            # its complete response; never synthesize host or workflow denials.
            sys.stdout.buffer.write(result.stdout)
    except Exception as exc:
        diagnostic(type(exc).__name__ + ': ' + str(exc)[:200])
    return 0


if __name__ == '__main__':
    sys.exit(main())
