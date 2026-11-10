"""Launch this project's own App-owned MCP companion from its runtime release."""
import os
from pathlib import Path
import sys
sys.dont_write_bytecode = True

data = Path(os.environ.get('BOARD_DATA_DIR') or Path.home()/'.codex/session-board-ui')
if (data/'service-disabled.json').is_file():
    sys.exit(0)
root = Path(__file__).resolve().parents[1]
os.environ['BOARD_DATA_DIR'] = os.environ.get('BOARD_DATA_DIR') or str(Path.home()/'.codex/session-board-ui')
launcher = root/'scripts/launch_native_relay'
os.chdir(root)
os.execv(str(launcher), [str(launcher), str(root/'scripts/app_native_companion.mjs')])
