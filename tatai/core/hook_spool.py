"""Local offline spool and ordered replay for non-blocking observation hooks (G13).

When the local board service is temporarily unreachable (restart, startup race,
or ensure_server timeout), hook clients fail open immediately and atomically
spool pure-observation notification events into `<DATA_DIR>/hook-spool/*.json`.
Once the board is running, `watch_board_events` periodically replays spooled
events in chronological order and deletes processed files.

Security and resource bounds:
- Directory mode `0700`, regular files mode `0600`, atomic temp-file rename.
- Symlink defense via `lstat` + `O_NOFOLLOW` on both write and read/replay.
- Per-event serialized size capped at 256 KiB.
- Total spooled file count capped at 500.
- Events older than 24 hours are discarded without replaying.
- Only pure-observation events are spooled; interactive/blocking decision hooks
  (e.g. PreToolUse, PermissionRequest, async rewake) are never spooled.
"""
import errno
import json
import math
import os
from pathlib import Path
import secrets
import stat
import sys
import threading
import time
from types import SimpleNamespace

SPOOL_DIR_NAME = 'hook-spool'
MAX_EVENT_BYTES = 256 * 1024
MAX_SPOOL_FILES = 500
MAX_SPOOL_AGE_SECONDS = 24 * 3600
TMP_STALE_SECONDS = 300

SPOOLABLE_EVENTS = {
    '/internal/board-hooks': frozenset({
        'SessionStart',
        'UserPromptSubmit',
        'Stop',
        'Interrupt',
    }),
    '/internal/claude-hooks': frozenset({
        'SessionStart',
        'UserPromptSubmit',
        'PostToolUse',
        'Notification',
        'Stop',
        'StopFailure',
        'SubagentStop',
        'SessionEnd',
    }),
    '/internal/antigravity-hooks': frozenset({
        'SessionStart',
        'PreInvocation',
        'PostInvocation',
        'PostToolUse',
        'Stop',
    }),
    '/internal/trae-hooks': frozenset({
        'SessionStart',
        'UserPromptSubmit',
        'PostToolUse',
        'Notification',
        'Stop',
    }),
}

_O_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
_replay_lock = threading.Lock()


def _ensure_scripts_on_path():
    scripts_dir = str(Path(__file__).resolve().parents[2] / 'scripts')
    if scripts_dir not in sys.path:
        sys.path.insert(1, scripts_dir)


def is_spoolable(endpoint_path, payload):
    """Return True only for pure-observation non-blocking hook events."""
    allowed = SPOOLABLE_EVENTS.get(endpoint_path)
    if allowed is None or not isinstance(payload, dict):
        return False
    if endpoint_path == '/internal/antigravity-hooks':
        event_name = payload.get('hookEventName')
    else:
        event_name = payload.get('hook_event_name')
    if endpoint_path == '/internal/claude-hooks' and payload.get('board_async_rewake') is True:
        return False
    return isinstance(event_name, str) and event_name in allowed


def _safe_spool_dir(data_dir, *, create=False):
    """Validate and optionally create `<data_dir>/hook-spool` with mode 0700 and no symlinks."""
    if data_dir is None:
        return None
    base = Path(data_dir)
    try:
        if os.path.lexists(str(base)):
            base_st = os.lstat(str(base))
            if not stat.S_ISDIR(base_st.st_mode):
                return None
        elif not create:
            return None
        else:
            base.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        return None

    spool = base / SPOOL_DIR_NAME
    try:
        if os.path.lexists(str(spool)):
            st = os.lstat(str(spool))
            if not stat.S_ISDIR(st.st_mode):
                return None
            if hasattr(os, 'getuid') and st.st_uid != os.getuid():
                return None
            if st.st_mode & 0o077:
                try:
                    os.chmod(str(spool), 0o700)
                except OSError:
                    pass
            return spool
        if not create:
            return None
        try:
            os.mkdir(str(spool), 0o700)
        except FileExistsError:
            pass
        st = os.lstat(str(spool))
        if not stat.S_ISDIR(st.st_mode):
            return None
        if hasattr(os, 'getuid') and st.st_uid != os.getuid():
            return None
        try:
            os.chmod(str(spool), 0o700)
        except OSError:
            pass
        return spool
    except OSError:
        return None


def _safe_unlink(path):
    try:
        os.unlink(str(path))
    except OSError:
        pass


def _read_spool_file(path, *, max_bytes=MAX_EVENT_BYTES):
    """Read and validate one spooled JSON file without ever following symlinks."""
    try:
        st_link = os.lstat(str(path))
    except OSError:
        return ('missing', None)
    if stat.S_ISLNK(st_link.st_mode):
        return ('symlink', None)
    if not stat.S_ISREG(st_link.st_mode):
        return ('invalid', None)
    try:
        fd = os.open(str(path), os.O_RDONLY | _O_NOFOLLOW)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return ('symlink', None)
        return ('unreadable', None)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return ('invalid', None)
        if st.st_size > max_bytes:
            return ('oversized', None)
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return ('oversized', None)
            chunks.append(chunk)
    except OSError:
        return ('unreadable', None)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    try:
        doc = json.loads(b''.join(chunks).decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return ('corrupt', None)
    if not isinstance(doc, dict):
        return ('corrupt', None)
    endpoint = doc.get('endpoint_path')
    payload = doc.get('payload')
    created_at = doc.get('created_at')
    if (
        not isinstance(endpoint, str)
        or not is_spoolable(endpoint, payload)
        or not isinstance(created_at, (int, float))
        or isinstance(created_at, bool)
        or not math.isfinite(float(created_at))
    ):
        return ('corrupt', None)
    return ('ok', {
        'endpoint_path': endpoint,
        'payload': payload,
        'created_at': float(created_at),
    })


def _list_json_entries(spool):
    try:
        names = sorted(
            name for name in os.listdir(str(spool))
            if name.endswith('.json') and not name.startswith('.')
        )
    except OSError:
        return []
    return [spool / name for name in names]


def _prune_expired_on_write(spool, now, max_age, max_bytes):
    """Best-effort prune of expired/corrupt/symlink entries when spool approaches capacity."""
    kept = 0
    for path in _list_json_entries(spool):
        status, doc = _read_spool_file(path, max_bytes=max_bytes)
        if status != 'ok':
            _safe_unlink(path)
            continue
        if (now - doc['created_at']) > max_age:
            _safe_unlink(path)
            continue
        kept += 1
    return kept


def spool_event(
    data_dir,
    endpoint_path,
    payload,
    *,
    now=None,
    max_files=MAX_SPOOL_FILES,
    max_bytes=MAX_EVENT_BYTES,
    max_age=MAX_SPOOL_AGE_SECONDS,
):
    """Atomically write one pure-observation hook event to `<data_dir>/hook-spool/`.

    Returns the created `Path`, or `None` if the event is non-spoolable,
    oversized, over the spool capacity limit, or if the spool directory is unsafe.
    """
    if not is_spoolable(endpoint_path, payload):
        return None
    ts = float(time.time() if now is None else now)
    entry = {
        'version': 1,
        'endpoint_path': endpoint_path,
        'payload': payload,
        'created_at': ts,
    }
    try:
        raw = json.dumps(entry, ensure_ascii=False, allow_nan=False).encode('utf-8')
    except (TypeError, ValueError):
        return None
    if len(raw) > max_bytes:
        return None

    spool = _safe_spool_dir(data_dir, create=True)
    if spool is None:
        return None

    existing = _list_json_entries(spool)
    if len(existing) >= max_files:
        kept = _prune_expired_on_write(spool, ts, max_age, max_bytes)
        if kept >= max_files:
            return None

    stamp = max(0, int(ts * 1_000_000))
    final_path = spool / f'{stamp:016d}-{secrets.token_hex(6)}.json'
    tmp_path = spool / f'.tmp-{os.getpid()}-{secrets.token_hex(6)}.part'
    fd = None
    try:
        fd = os.open(
            str(tmp_path),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW,
            0o600,
        )
        view = memoryview(raw)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.close(fd)
        fd = None
        try:
            os.chmod(str(tmp_path), 0o600)
        except OSError:
            pass
        os.replace(str(tmp_path), str(final_path))
        return final_path
    except OSError:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        _safe_unlink(tmp_path)
        return None


def try_spool_event(data_dir, endpoint_path, payload, **kwargs):
    """Fail-open wrapper around `spool_event`; never raises."""
    try:
        return spool_event(data_dir, endpoint_path, payload, **kwargs)
    except Exception:
        return None


def pending_count(data_dir):
    """Return count of regular pending `.json` spool files without following symlinks."""
    spool = _safe_spool_dir(data_dir, create=False)
    if spool is None:
        return 0
    count = 0
    for path in _list_json_entries(spool):
        try:
            st = os.lstat(str(path))
            if stat.S_ISREG(st.st_mode):
                count += 1
        except OSError:
            continue
    return count


def _cleanup_stale_temps(spool, now):
    try:
        names = os.listdir(str(spool))
    except OSError:
        return
    for name in names:
        if not name.startswith('.tmp-'):
            continue
        path = spool / name
        try:
            st = os.lstat(str(path))
            if stat.S_ISLNK(st.st_mode) or (now - st.st_mtime) > TMP_STALE_SECONDS:
                _safe_unlink(path)
        except OSError:
            continue


def _replay_one(board, endpoint_path, payload, created_at, live_snapshot):
    """Replay one validated pure-observation event onto `board`.

    Returns `'replayed'`, `'skipped'` (superseded by newer live state), or `'dropped'`.
    """
    from tatai.core.board import remove_session_row
    _ensure_scripts_on_path()
    shim = SimpleNamespace(server=board)

    if endpoint_path == '/internal/board-hooks':
        import board_hook_dispatch
        import cli_continuations
        from tatai.web.handlers.codex import CodexHandlers

        name = payload.get('hook_event_name')
        sid = payload.get('session_id')
        if name not in SPOOLABLE_EVENTS['/internal/board-hooks']:
            return 'dropped'
        if not isinstance(sid, str) or not board_hook_dispatch.SESSION_RE.fullmatch(sid):
            return 'dropped'
        child_root = cli_continuations.root_for_child(sid, 'codex')
        target_sid = payload.get('root_session_id') or child_root or sid
        if live_snapshot.get(target_sid, 0.0) > created_at:
            return 'skipped'
        if name in {'UserPromptSubmit', 'Interrupt'}:
            CodexHandlers.record_plugin_activity(shim, dict(payload))
        return 'replayed'

    if endpoint_path == '/internal/claude-hooks':
        import claude_hook_dispatch
        from tatai.core.dispatch import resolve_board_session
        from tatai.web.handlers.claude import ClaudeHandlers

        event = claude_hook_dispatch.normalize(payload)
        if event.get('subagent'):
            root_sid, is_child = event['session_id'], False
        else:
            root_sid, is_child = resolve_board_session(
                board,
                'claude',
                event['session_id'],
                event.get('native_session_id'),
                event.get('root_session_id'),
                event.get('cwd'),
            )
        event['root_board_sid'] = root_sid
        event['is_child_continuation'] = is_child
        if live_snapshot.get(root_sid, 0.0) > created_at:
            return 'skipped'
        ClaudeHandlers.record_claude_activity(shim, event, continuing=False, standby_until=None)
        return 'replayed'

    if endpoint_path == '/internal/antigravity-hooks':
        import antigravity_hook_dispatch
        import antigravity_sessions
        from tatai.core.dispatch import resolve_board_session
        from tatai.web.handlers.antigravity import AntigravityHandlers

        event = antigravity_hook_dispatch.normalize(payload)
        sid = event['session_id']
        if event.get('transcript_path') and antigravity_sessions.is_subagent_transcript(event['transcript_path']):
            with board.lock:
                board.excluded_sessions.add(sid)
                remove_session_row(board.sessions, sid, reason='antigravity_subagent_spool', source='core.hook_spool._replay_one', excluded=True)
                board.followups.pop(sid, None)
            return 'replayed'
        root_sid, is_child = resolve_board_session(
            board,
            'antigravity',
            sid,
            event.get('native_session_id'),
            event.get('root_session_id'),
            event.get('cwd'),
        )
        event['root_board_sid'] = root_sid
        event['is_child_continuation'] = is_child
        if live_snapshot.get(root_sid, 0.0) > created_at:
            return 'skipped'
        AntigravityHandlers.record_antigravity_activity(shim, event, continuing=False, standby_until=None)
        return 'replayed'

    if endpoint_path == '/internal/trae-hooks':
        import session_hosts
        from tatai.web.handlers.codex import CodexHandlers

        event = session_hosts.normalize_trae(payload)
        sid = event['session_id']
        if live_snapshot.get(sid, 0.0) > created_at:
            return 'skipped'
        if event['hook_event_name'] == 'Stop':
            session_hosts.finish(event)
        if event['hook_event_name'] in {'UserPromptSubmit', 'Stop'}:
            CodexHandlers.record_plugin_activity(shim, event)
        return 'replayed'

    return 'dropped'


def replay_pending_spool(
    board,
    *,
    data_dir=None,
    now=None,
    max_age=MAX_SPOOL_AGE_SECONDS,
    max_bytes=MAX_EVENT_BYTES,
):
    """Replay pending spooled hook events in chronological order and remove processed files."""
    if data_dir is None:
        from tatai import paths as tatai_paths
        data_dir = tatai_paths.DATA_DIR
    stats = {'replayed': 0, 'skipped': 0, 'dropped': 0, 'errors': 0}
    spool = _safe_spool_dir(data_dir, create=False)
    if spool is None:
        return stats
    with _replay_lock:
        ts = float(time.time() if now is None else now)
        _cleanup_stale_temps(spool, ts)
        entries = _list_json_entries(spool)
        if not entries:
            return stats

        with board.lock:
            live_snapshot = {
                sid: float(task.get('updated_at') or 0.0)
                for sid, task in getattr(board, 'sessions', {}).items()
                if isinstance(task, dict)
            }

        loaded = []
        for path in entries:
            status, doc = _read_spool_file(path, max_bytes=max_bytes)
            if status != 'ok':
                _safe_unlink(path)
                stats['dropped'] += 1
                continue
            if (ts - doc['created_at']) > max_age:
                _safe_unlink(path)
                stats['dropped'] += 1
                continue
            loaded.append((doc['created_at'], path.name, path, doc))

        loaded.sort(key=lambda item: (item[0], item[1]))
        for created_at, _name, path, doc in loaded:
            try:
                outcome = _replay_one(
                    board,
                    doc['endpoint_path'],
                    doc['payload'],
                    created_at,
                    live_snapshot,
                )
                if outcome in stats:
                    stats[outcome] += 1
            except Exception:
                stats['errors'] += 1
            finally:
                _safe_unlink(path)

        if stats['replayed'] > 0 and hasattr(board, 'events'):
            try:
                with board.events:
                    board.event_seq = getattr(board, 'event_seq', 0) + 1
                    board.events.notify_all()
            except Exception:
                pass
    return stats
