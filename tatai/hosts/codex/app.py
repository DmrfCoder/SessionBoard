"""What the board reads from the Codex App: which tasks are Codex's, cached hook-only suggestions,
the companion relay socket, unread state and project folders."""
import json
import socket

from app_native_bridge import RELAY_SOCKET

from tatai import paths
from tatai.core.ids import SESSION_ID_RE


def codex_task(task):
    """Only Codex tasks may be checked against the Codex App or its rollouts."""
    return task.get('provider') in {None, 'codex'} and not task.get('is_team_root')


CODEX_SUGGESTION_HEADER = (
    'This is an app-generated request for a suggested next user message. '
    'The user did not write this message.'
)


def cached_codex_suggestions(restored, created_ids):
    """Identify cached hook-only suggestions, preserving real and archived chats."""
    candidates = {sid for sid, row in restored.items()
                  if sid not in created_ids and codex_task(row) and not row.get('created_by_board')
                  and row.get('last_event') in {'UserPromptSubmit', 'Interrupt'}
                  and row.get('title') == CODEX_SUGGESTION_HEADER}
    for directory in (paths.SESSIONS_DIR, paths.SESSIONS_DIR.with_name('archived_sessions')):
        if not candidates:
            break
        for path in directory.rglob('*.jsonl'):
            if match := SESSION_ID_RE.search(path.name):
                candidates.discard(match.group(1))
    return candidates


def relay_connected(path=RELAY_SOCKET):
    """Report whether the board can open the local companion socket now."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(0.2)
            client.connect(str(path))
        return True
    except OSError:
        return False


def app_unread_ids(state):
    """Read the local Codex App's unread IDs across identities in its persisted sidebar state."""
    read_state = state.get('electron-thread-read-state-v1') or {}
    by_identity = read_state.get('unreadByIdentity')
    if not isinstance(by_identity, dict) or not by_identity:
        return None
    unread = set()
    saw_hosts = False
    for hosts in by_identity.values():
        if not isinstance(hosts, dict):
            continue
        saw_hosts = True
        for (host, ids) in hosts.items():
            if isinstance(host, str) and (host == 'local' or host.startswith('local:')) and isinstance(ids, list):
                unread.update((item for item in ids if isinstance(item, str)))
    return unread if saw_hosts else None


_codex_roots_cache = {'mtime': None, 'roots': {}}


def codex_project_roots():
    """Codex App project folders and their names, re-read only when the state file changes."""
    try:
        mtime = paths.GLOBAL_STATE.stat().st_mtime
    except OSError:
        return _codex_roots_cache['roots']
    if mtime != _codex_roots_cache['mtime']:
        roots = {}
        try:
            state = json.loads(paths.GLOBAL_STATE.read_text(encoding='utf-8'))
            for project in (state.get('local-projects') or {}).values():
                if isinstance(project, dict) and isinstance(project.get('name'), str):
                    for root in project.get('rootPaths') or []:
                        if isinstance(root, str):
                            roots.setdefault(root, project['name'])
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            return _codex_roots_cache['roots']
        _codex_roots_cache.update(mtime=mtime, roots=roots)
    return _codex_roots_cache['roots']
