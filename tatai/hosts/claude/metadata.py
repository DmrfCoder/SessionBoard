"""Claude Desktop App titles and local ids for the Claude sessions the board observes, refreshed in the background."""
import time

import claude_sessions
import observed_sessions

from tatai import paths
from tatai.core.observed import persist_observed
from tatai.hosts.origins import apply_session_origin


def apply_claude_metadata(board, metadata):
    """Desktop App titles and local ids for observed Claude sessions (best effort)."""
    changed = False
    with board.lock:
        for task in board.sessions.values():
            if task.get('provider') != 'claude':
                continue
            if 'model' in task and not observed_sessions.clean_model_name(task.get('model')):
                task.pop('model', None)
                changed = True
            item = metadata.get(task.get('native_session_id')) or {}
            for key in ('title', 'desktop_local_id'):
                if item.get(key) and task.get(key) != item[key]:
                    task[key] = item[key]
                    changed = True
            if item.get('desktop_local_id') and apply_session_origin(task):
                changed = True
    if changed:
        persist_observed(board)
    return changed


def refresh_claude_metadata(board):
    last_sessions_revision = last_metadata_revision = None
    wanted = False
    while True:
        try:
            with board.lock:
                sessions_revision = board.memory_state_revision()
                sessions_changed = sessions_revision is None or sessions_revision != last_sessions_revision
                if sessions_changed:
                    wanted = any(task.get('provider') == 'claude' for task in board.sessions.values())
            if wanted:
                metadata, metadata_revision = claude_sessions.desktop_metadata_with_revision()
                if sessions_changed or metadata_revision != last_metadata_revision:
                    apply_claude_metadata(board, metadata)
                last_metadata_revision = metadata_revision
            last_sessions_revision = sessions_revision
        except Exception as exc:
            with (paths.DATA_DIR / 'metadata.log').open('a') as output:
                output.write(f'{time.time():.0f} claude: {type(exc).__name__}: {exc}\n')
        time.sleep(20)
