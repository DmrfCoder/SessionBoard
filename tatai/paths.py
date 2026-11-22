"""Runtime locations of this board instance: listening address, data directory, host data.

decisions.md D3: runtime path constants live here and nowhere else. Read them
as module attributes at the point of use (``paths.DATA_DIR``), never
``from tatai.paths import ...``: tests patch exactly these attributes
(``patch.object(paths, 'DATA_DIR', tmp)``), and a copied name would keep the
real value.

Values are computed once at import, from the environment and tatai.identity,
exactly as scripts/server.py computed them before the split. A derived path
does not follow a patched parent: a test that moves DATA_DIR and also needs the
uploads elsewhere patches UPLOADS_DIR as well.
"""
import os
from pathlib import Path

from tatai import identity

# Listening address of the board service.
HOST = '127.0.0.1'
PORT = int(os.environ.get(identity.ENV_PORT, str(identity.DEFAULT_PORT)))

# This board's own data.
DATA_DIR = Path(os.environ.get(identity.ENV_DATA_DIR) or Path.home() / identity.DATA_DIR_PARENT / identity.DATA_DIR_NAME)
CLAUDE_USAGE_PATH = DATA_DIR / 'claude-plan-usage.json'
ANTIGRAVITY_USAGE_PATH = DATA_DIR / 'antigravity-plan-usage.json'
READ_MARKERS_FILE = DATA_DIR / 'read-markers.json'
ARCHIVED_FILE = DATA_DIR / 'archived-sessions.json'
FOLLOWUP_REQUESTS_FILE = DATA_DIR / 'followup-requests.json'
CREATED_THREADS_FILE = DATA_DIR / 'created-threads.json'
UPLOADS_DIR = DATA_DIR / 'uploads'
DRAFTS_DIR = UPLOADS_DIR / '.drafts'  # images pasted into a session that does not exist yet

# Codex's own data, only read.
SESSIONS_DIR = Path.home() / '.codex' / 'sessions'
GLOBAL_STATE = Path.home() / '.codex' / '.codex-global-state.json'

# Static files of this checkout or release: tatai/ sits beside scripts/ and assets/.
ASSETS_DIR = Path(__file__).resolve().parents[1] / 'assets'
