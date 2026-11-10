"""Stable original-conversation Hook client for this installation only."""
import json
import os
from pathlib import Path
import subprocess
import sys

data=Path.home()/'.codex/session-board-ui'
if (data/'service-disabled.json').is_file():sys.exit(0)
location=json.loads((data/'runtime-location.json').read_text())
root=Path(location['root']).resolve()
if data/'runtime/releases' not in root.parents:raise RuntimeError('Invalid own TRAE runtime')
env=dict(os.environ)
env['BOARD_DATA_DIR']=str(data)
result=subprocess.run([sys.executable,'-B',str(root/'scripts/trae_hook.py'),*sys.argv[1:]],
    input=sys.stdin.buffer.read(),capture_output=True,env=env,timeout=65)
sys.stdout.buffer.write(result.stdout);sys.stderr.buffer.write(result.stderr)
sys.exit(result.returncode)
