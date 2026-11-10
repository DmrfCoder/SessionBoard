"""Launch only this board's App-owned companion from its own installed release."""
import json
import os
from pathlib import Path
import sys
sys.dont_write_bytecode = True

data = Path.home()/'.codex/session-board-ui'
if (data/'service-disabled.json').is_file():
    sys.exit(0)
location = json.loads((data/'runtime-location.json').read_text())
root = Path(location['root']).resolve()
if data/'runtime/releases' not in root.parents:
    raise RuntimeError('Invalid independent board runtime')
os.environ['BOARD_DATA_DIR'] = str(data)
# Avoid inheriting the other project's plugin/runtime data paths.
os.environ.pop('CONTEXT_DATA_DIR', None)
os.environ.pop('PLUGIN_DATA', None)
launcher = root/'scripts/launch_native_relay'
os.chdir(root)
os.execv(str(launcher), [str(launcher), str(root/'scripts/app_native_companion.mjs')])
