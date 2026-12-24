"""Server-owned dispatch provenance and channel inheritance for new sessions."""
import copy
import json
import math
import os
import stat
import time

import cli_continuations
import session_hosts
from tatai import paths
from tatai.core import teams
from tatai.core.ids import UUID_TEXT

SESSION_DISPATCH_SOURCES_FILENAME = 'session-dispatch-sources.json'
_MAX_BYTES = 8 * 1024 * 1024
_TEXT_FIELDS = ('source_title', 'source_team_id', 'source_team_name', 'source_role_id',
                'source_role_mention', 'source_role_name', 'source_provider', 'source_model',
                'schedule_job_id', 'schedule_name', 'caller')
_RESOLUTIONS = {'inherited_team', 'inherited_single', 'default_team_fallback', 'explicit'}


def _text(value, limit=240):
    return ''.join(c for c in value if ord(c) >= 32 and not 127 <= ord(c) <= 159).strip()[:limit] if isinstance(value, str) else ''


def _sid(value):
    if value is None or value == '':
        return None
    if not isinstance(value, str) or not UUID_TEXT.fullmatch(value.strip().lower()):
        raise ValueError('source_session_id')
    return value.strip().lower()


def _clean_entry(raw):
    if not isinstance(raw, dict) or raw.get('kind') not in {'team', 'session', 'schedule', 'api'}:
        raise ValueError('dispatch_source')
    stamp = raw.get('dispatched_at')
    if type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp < 0:
        raise ValueError('dispatched_at')
    resolution = raw.get('channel_resolution', 'explicit')
    if resolution not in _RESOLUTIONS:
        raise ValueError('channel_resolution')
    entry = dict(kind=raw['kind'], dispatched_at=float(stamp), channel_resolution=resolution,
                 source_session_id=_sid(raw.get('source_session_id')),
                 source_worker_session_id=_sid(raw.get('source_worker_session_id')))
    for key in _TEXT_FIELDS:
        if raw.get(key) is not None:
            entry[key] = _text(raw[key], 60 if key == 'caller' else 240)
    return entry


def load_session_dispatch_sources(board):
    path = paths.DATA_DIR / SESSION_DISPATCH_SOURCES_FILENAME
    with board.lock:
        stored = getattr(board, 'session_dispatch_sources', None)
        if stored is not None and getattr(board, '_session_dispatch_sources_path', None) == path:
            return copy.deepcopy(dict(stored))
    stored = {}
    fd = -1
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0))
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_size <= _MAX_BYTES:
            with os.fdopen(fd, 'r', encoding='utf-8') as stream:
                fd = -1
                raw = json.load(stream)
            if isinstance(raw, dict):
                for sid, entry in raw.items():
                    try:
                        stored[_sid(sid)] = _clean_entry(entry)
                    except ValueError:
                        continue
                stored.pop(None, None)
    except (OSError, ValueError):
        pass
    finally:
        if fd >= 0:
            os.close(fd)
    with board.lock:
        if (getattr(board, 'session_dispatch_sources', None) is None
                or getattr(board, '_session_dispatch_sources_path', None) != path):
            board.session_dispatch_sources = stored
            board._session_dispatch_sources_path = path
        return copy.deepcopy(dict(board.session_dispatch_sources))


def set_session_dispatch_source(board, session_id, raw_entry):
    if raw_entry is None:
        return False
    sid = _sid(session_id)
    if sid is None:
        raise ValueError('session_id')
    entry = _clean_entry(raw_entry)
    from tatai.web.handlers.sessions import _file_persist_lock, _persist_session_json
    with _file_persist_lock(board):
        stored = load_session_dispatch_sources(board)
        if stored.get(sid) == entry:
            return False
        stored[sid] = entry
        if len(json.dumps(stored, ensure_ascii=True).encode('utf-8')) > _MAX_BYTES:
            raise ValueError('session_dispatch_sources too large')
        _persist_session_json(paths.DATA_DIR / SESSION_DISPATCH_SOURCES_FILENAME, stored, ensure_ascii=True)
        with board.lock:
            board.session_dispatch_sources[sid] = entry
    bump = getattr(board, 'bump_event_seq', None)
    if callable(bump):
        bump()
    return True


def enrich_dispatch_source(board, raw_entry, *, custom_titles=None, sessions_map=None, archived_map=None):
    if not raw_entry:
        return None
    entry = _clean_entry(raw_entry)
    with board.lock:
        sessions_map = dict(getattr(board, 'sessions', {})) if sessions_map is None else sessions_map
        custom_titles = dict(getattr(board, 'custom_titles', {})) if custom_titles is None else custom_titles
        archived_map = dict(getattr(board, 'archived_sessions', {})) if archived_map is None else archived_map
    sid = entry['source_session_id']
    row = sessions_map.get(sid) or {}
    entry['source_title'] = custom_titles.get(sid) or row.get('title') or entry.get('source_title', '')
    entry['source_exists'] = bool(sid and sid in sessions_map)
    entry['source_archived'] = bool(sid and (archived_map.get(sid) or row.get('board_archived')))
    return entry


def strip_internal_dispatch_fields(payload):
    if isinstance(payload, dict):
        payload.pop('_resolved_dispatch_source', None)
        payload.pop('_dispatch_resolved', None)
    return payload


def _argument(handler, payload, name, alias, header):
    for key in (name, alias):
        if key in payload:
            return payload[key]
    return (getattr(handler, 'headers', None) or {}).get(header)


def _known_source(board, sid):
    with board.lock:
        if sid in getattr(board, 'sessions', {}):
            return True
    return bool(teams.get_team_session(sid, allow_migration=False)
                or teams.resolve_worker_session_origin(sid)
                or cli_continuations.root_for_child(sid))


def _canonical_source(board, sid):
    """Map native UUIDs only through exact host identities, never path/time heuristics."""
    if not sid or _known_source(board, sid):
        return sid
    candidates = [session_hosts.canonical(provider, sid) for provider in ('antigravity', 'claude')]
    with board.lock:
        candidates.extend(key for key, row in getattr(board, 'sessions', {}).items()
                          if str(row.get('native_session_id') or '').lower() == sid)
    for candidate in dict.fromkeys(candidates):
        if candidate != sid and _known_source(board, candidate):
            return candidate
    return sid


def resolve_thread_dispatch(handler, payload):
    """Resolve once, after HTTP callers have stripped untrusted internal fields."""
    if not isinstance(payload, dict):
        raise ValueError('payload')
    if payload.get('_dispatch_resolved') is True:
        return payload
    original = _sid(_argument(handler, payload, 'source_session_id', 'dispatched_from_session_id', 'X-Tower-Source-Session'))
    role_key = _argument(handler, payload, 'source_role_id', 'dispatched_by_role', 'X-Tower-Source-Role')
    caller = _text(_argument(handler, payload, 'caller', 'dispatched_by', 'X-Tower-Caller'), 60)
    principal_fn = getattr(handler, 'current_principal', None)
    principal = principal_fn() if callable(principal_fn) else None
    kind = getattr(principal, 'kind', 'unknown')
    origin = (getattr(handler, 'headers', None) or {}).get('Origin')
    valid_origin = getattr(handler, 'valid_write_origin', None)
    human = kind in {'browser', 'remote_device'} or (kind == 'legacy' and bool(origin)
             and (valid_origin() is True if callable(valid_origin) else True))
    if kind == 'share_guest' and original:
        raise ValueError('source_session_id unavailable to guest')
    if human and not original:
        payload['_dispatch_resolved'] = True
        return payload
    board = handler.server
    root = _canonical_source(board, original)
    inferred_role = None
    visited = set()
    while root and root not in visited:
        visited.add(root)
        cli_root = cli_continuations.root_for_child(root)
        if cli_root and cli_root != root:
            root = cli_root
            continue
        origin = teams.resolve_worker_session_origin(root)
        if origin:
            inferred_role = inferred_role or origin.get('role_id')
            if origin['root_session_id'] != root:
                root = origin['root_session_id']
                continue
        break
    info = teams.get_team_session(root, allow_migration=False) if root else None
    enabled_team = bool(info and info['state'].get('enabled', True) is True)
    with board.lock:
        row = dict(getattr(board, 'sessions', {}).get(root) or {})
        followup = dict(getattr(board, 'followups', {}).get(root) or {})
        title = (getattr(board, 'custom_titles', {}).get(root) or row.get('title') or '')
    role = None
    if info:
        candidate = role_key if role_key not in (None, '') else inferred_role
        candidate = teams.base_role_id(candidate.lstrip('@').strip()) if isinstance(candidate, str) else candidate
        role = next((r for r in info['config'].get('roles', []) if candidate in (r['id'], r['mention'])), None)
        if role_key not in (None, '') and role is None:
            raise ValueError('source_role_id')
    elif role_key not in (None, ''):
        raise ValueError('source_role_id')
    entry = dict(kind='team' if enabled_team else 'session' if row else 'api',
                 dispatched_at=time.time(), source_session_id=root,
                 source_worker_session_id=original if root != original else None,
                 source_title=title, channel_resolution='explicit')
    if caller:
        entry['caller'] = caller
    if enabled_team:
        entry.update(source_team_id=info['config'].get('id'), source_team_name=info['config'].get('name'))
        if role:
            entry.update(source_role_id=role['id'], source_role_mention=role['mention'], source_role_name=role['name'])
    elif row:
        entry.update(source_provider=row.get('provider') or 'codex', source_model=followup.get('model') or row.get('model'))
    unspecified = (not payload.get('team') and not payload.get('presetId')
                   and payload.get('host') in (None, '', 'team'))
    if unspecified:
        if enabled_team:
            payload.update(host='team', team=copy.deepcopy(info['config']))
            entry['channel_resolution'] = 'inherited_team'
        elif row and (row.get('provider') or 'codex') in {'codex', 'claude', 'antigravity'}:
            provider = row.get('provider') or 'codex'
            payload['host'] = provider
            for key in ('model', 'effort', *(['model_provider', 'codex_profile'] if provider == 'codex' else [])):
                if key not in payload:
                    value = followup.get(key) if followup.get(key) is not None else row.get(key)
                    if value is not None:
                        payload[key] = value
            if provider == 'antigravity' and 'antigravity_transport' not in payload:
                endpoint = followup.get('endpoint') or row.get('endpoint')
                if endpoint in ('antigravity_cli', 'antigravity_app'):
                    payload['antigravity_transport'] = 'cli' if endpoint == 'antigravity_cli' else 'app'
            entry['channel_resolution'] = 'inherited_single'
        elif not human or (row.get('provider') == 'trae'):
            from tatai.web.handlers.sessions import load_ui_preferences
            remembered = load_ui_preferences(board).get('last_team_preset_id')
            presets = teams.load_catalog().get('presets') or []
            chosen = next((p for p in presets if p['id'] == remembered), None) or (presets[0] if presets else None)
            if chosen:
                payload.update(host='team', team=copy.deepcopy(chosen))
                entry['channel_resolution'] = 'default_team_fallback'
    payload['_resolved_dispatch_source'] = _clean_entry(entry)
    payload['_dispatch_resolved'] = True
    return payload


def build_schedule_dispatch_source(board, job):
    """Create server-owned schedule metadata for launchers (wired in milestone two)."""
    from types import SimpleNamespace
    payload = {'source_session_id': job.get('created_by_session_id'), 'host': 'explicit_schedule'}
    handler = SimpleNamespace(server=board, headers={}, current_principal=lambda: SimpleNamespace(kind='local_tool'))
    resolve_thread_dispatch(handler, payload)
    entry = dict(payload['_resolved_dispatch_source'], kind='schedule',
                 schedule_job_id=job.get('job_id'), schedule_name=job.get('name'))
    return _clean_entry(entry)
