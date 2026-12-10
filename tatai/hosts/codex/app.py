"""What the board reads from the Codex App: which tasks are Codex's, cached hook-only suggestions,
the companion relay socket, unread state, project folders, and background thread archiving."""
import json
import logging
import os
import socket
import threading

from app_native_bridge import RELAY_SOCKET
from app_server_bridge import query_app_server

from tatai import paths
from tatai.core.ids import SESSION_ID_RE, UUID_TEXT

_log = logging.getLogger(__name__)

_bg_archive_lock = threading.Lock()
_ARCHIVED_CODEX_THREADS = {}
_ARCHIVING_CODEX_INFLIGHT = set()
_MAX_ARCHIVED_CODEX_CACHE = 512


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


def _normalize_codex_thread_id(native_thread_id):
    if not isinstance(native_thread_id, str):
        return None
    tid = native_thread_id.strip().lower()
    if not UUID_TEXT.fullmatch(tid):
        return None
    return tid


def _is_archived_rollout(thread_id):
    """Return True when the rollout file is already present under `archived_sessions`."""
    try:
        archived_dir = paths.SESSIONS_DIR.with_name('archived_sessions')
        if not archived_dir.is_dir():
            return False
        return any(archived_dir.glob(f'*{thread_id}.jsonl'))
    except OSError:
        return False


def _remember_archived_codex_thread(thread_id):
    if len(_ARCHIVED_CODEX_THREADS) >= _MAX_ARCHIVED_CODEX_CACHE:
        _ARCHIVED_CODEX_THREADS.pop(next(iter(_ARCHIVED_CODEX_THREADS)), None)
    _ARCHIVED_CODEX_THREADS[thread_id] = True


def _run_codex_archive_rpc_batch(thread_ids, *, timeout=15.0, query_fn=None):
    """Send a batched `thread/archive` RPC call over one temporary `codex app-server` connection."""
    reqs = [('thread/archive', {'threadId': tid}) for tid in thread_ids]
    fn = query_fn or query_app_server
    try:
        if query_fn is None and timeout != 15.0:
            results = fn(reqs, timeout=timeout)
        else:
            results = fn(reqs)
    except Exception as exc:
        _log.warning('Codex background thread archive RPC failed for %d thread(s): %s', len(thread_ids), exc)
        return {tid: False for tid in thread_ids}

    if not isinstance(results, (list, tuple)):
        _log.warning('Codex background thread archive returned unexpected payload: %r', type(results).__name__)
        return {tid: False for tid in thread_ids}

    outcomes = {}
    for idx, tid in enumerate(thread_ids):
        res = results[idx] if idx < len(results) else None
        if isinstance(res, dict) and 'error' not in res:
            outcomes[tid] = True
            continue
        err_msg = res.get('error') if isinstance(res, dict) else f'unexpected response: {res!r}'
        err_lower = str(err_msg or '').lower()
        if 'already archived' in err_lower or ('no rollout found' in err_lower and _is_archived_rollout(tid)):
            outcomes[tid] = True
            continue
        _log.warning('Codex background thread archive failed for %s: %s', tid, err_msg)
        outcomes[tid] = False
    return outcomes


def _execute_reserved_codex_archive(to_archive, *, timeout=15.0, query_fn=None):
    try:
        rpc_outcomes = _run_codex_archive_rpc_batch(to_archive, timeout=timeout, query_fn=query_fn)
        with _bg_archive_lock:
            for tid, ok in rpc_outcomes.items():
                if ok:
                    _remember_archived_codex_thread(tid)
        return rpc_outcomes
    finally:
        with _bg_archive_lock:
            for tid in to_archive:
                _ARCHIVING_CODEX_INFLIGHT.discard(tid)


def archive_codex_background_threads(native_thread_ids, *, force=False, timeout=15.0, query_fn=None):
    """Synchronously archive one or more RETIRED Codex background threads via `thread/archive`.

    SAFETY BOUNDARY (empirically verified against `codex app-server`):
    - `thread/archive` moves the rollout from `sessions/` to `archived_sessions/` and removes it from
      Codex Desktop App's active sidebar (`thread/list(archived=false)`).
    - `codex app-server` REJECTS `thread/resume` on archived threads (`session <id> is archived`).
    - Therefore, callers MUST ONLY archive retired / rotated-out / completed one-shot threads,
      NEVER active resident worker threads that may still be resumed.
    """
    if query_fn is None and os.environ.get('TATAI_TEST_GUARD_LOG'):
        return {}

    unique_ids = []
    seen = set()
    for raw in native_thread_ids or ():
        tid = _normalize_codex_thread_id(raw)
        if tid and tid not in seen:
            seen.add(tid)
            unique_ids.append(tid)
    if not unique_ids:
        return {}

    outcomes = {}
    to_archive = []
    with _bg_archive_lock:
        for tid in unique_ids:
            if not force and tid in _ARCHIVED_CODEX_THREADS:
                outcomes[tid] = True
                continue
            if tid in _ARCHIVING_CODEX_INFLIGHT:
                outcomes[tid] = False
                continue
            _ARCHIVING_CODEX_INFLIGHT.add(tid)
            to_archive.append(tid)

    if not to_archive:
        return outcomes

    rpc_outcomes = _execute_reserved_codex_archive(to_archive, timeout=timeout, query_fn=query_fn)
    outcomes.update(rpc_outcomes)
    return outcomes


def archive_codex_background_thread(native_thread_id, *, force=False, timeout=15.0, query_fn=None):
    """Synchronously archive a single RETIRED Codex background thread via `thread/archive`.

    NEVER call on an active resident worker thread that will still be resumed via `thread/resume`.
    """
    tid = _normalize_codex_thread_id(native_thread_id)
    if not tid:
        return False
    outcomes = archive_codex_background_threads([tid], force=force, timeout=timeout, query_fn=query_fn)
    return bool(outcomes.get(tid, False))


def schedule_archive_codex_background_threads(native_thread_ids, *, force=False, timeout=15.0, query_fn=None):
    """Non-blocking batch wrapper to archive RETIRED Codex background threads in one app-server call.

    Returns the number of threads scheduled for archiving (0 if all were invalid, cached, in-flight,
    or blocked by `TATAI_TEST_GUARD_LOG`).
    """
    if query_fn is None and os.environ.get('TATAI_TEST_GUARD_LOG'):
        return 0
    candidates = []
    seen = set()
    with _bg_archive_lock:
        for raw in native_thread_ids or ():
            tid = _normalize_codex_thread_id(raw)
            if not tid or tid in seen:
                continue
            seen.add(tid)
            if not force and tid in _ARCHIVED_CODEX_THREADS:
                continue
            if tid in _ARCHIVING_CODEX_INFLIGHT:
                continue
            _ARCHIVING_CODEX_INFLIGHT.add(tid)
            candidates.append(tid)
    if not candidates:
        return 0
    try:
        threading.Thread(
            target=_execute_reserved_codex_archive,
            args=(candidates,),
            kwargs={'timeout': timeout, 'query_fn': query_fn},
            daemon=True,
        ).start()
    except Exception:
        with _bg_archive_lock:
            for tid in candidates:
                _ARCHIVING_CODEX_INFLIGHT.discard(tid)
        raise
    return len(candidates)


def schedule_archive_codex_background_thread(native_thread_id, *, force=False, timeout=15.0, query_fn=None):
    """Non-blocking wrapper to archive a single RETIRED Codex background thread via `thread/archive`.

    SAFETY BOUNDARY: ONLY call on retired / rotated-out / completed one-shot Codex threads,
    NEVER on active resident worker threads (archived threads cannot be resumed via `thread/resume`).
    Returns True if a background archive thread was scheduled, False otherwise.
    """
    return schedule_archive_codex_background_threads(
        [native_thread_id], force=force, timeout=timeout, query_fn=query_fn,
    ) > 0
