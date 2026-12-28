"""HTTP handlers for the session list: projects, image uploads, read and archive marks, outbox dismissal,
and in-web file previews."""
import errno
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import threading
import tempfile
import time
from urllib.parse import parse_qs, parse_qsl, urlsplit

import antigravity_sessions
from app_server_bridge import query_app_server
import cli_continuations
import file_preview
import followup_outbox

from tatai import paths
from tatai.core.outbox import _synthetic_followup_id
from tatai.core.session_search import search_sessions
from tatai.core.uploads import (IMAGE_FORMATS, VIDEO_FORMATS, MAX_IMAGE_BYTES, MAX_VIDEO_BYTES,
                                MAX_MESSAGE_IMAGES, UPLOADED_MEDIA_PATH_RE, prune_drafts)
from tatai.core.video_media import process_uploaded_video
from tatai.core.workspace import chat_folder
from tatai.remote.envelope import normalize_slug
from tatai.remote.link import RelayEndpoint
from tatai.remote.peer_hub import PeerStore
from tatai.remote.storage import StorageError

PINNED_SESSIONS_FILENAME = 'pinned-sessions.json'
CUSTOM_TITLES_FILENAME = 'custom-titles.json'
SESSION_TOPICS_FILENAME = 'session-topics.json'
UI_PREFERENCES_FILENAME = 'ui-preferences.json'
_UI_PREF_ID_RE = re.compile(r'^[A-Za-z0-9._-]{1,64}$')
_TOPIC_KEY_RE = re.compile(r'^[^\s\x00-\x1f\x7f]{1,128}$')
TOPIC_SOURCE_KINDS = frozenset({'manual', 'feishu_group', 'feishu_dm'})
TOPIC_FIELDS = ('group_id', 'group_name', 'topic_key', 'topic_title', 'source_kind', 'summary_one_liner', 'source_url')
_TOPIC_SOURCE_URL_MAX_LEN = 1000
_TOPIC_SOURCE_URL_SENSITIVE_PARAMS = ('token', 'secret', 'password', 'credential', 'signature')
_UI_PREF_UNSET = object()
_MAX_KNOWN_COMPUTERS = 24


def normalize_computer_order(raw):
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError('computer_order')
    out = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned or not _UI_PREF_ID_RE.fullmatch(cleaned) or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
        if len(out) >= 32:
            break
    return out


def normalize_known_computers(raw):
    if not isinstance(raw, list):
        raise ValueError('known_computers')
    computers = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        agent_id = item.get('agent_id')
        if not isinstance(agent_id, str) or not _UI_PREF_ID_RE.fullmatch(agent_id) or agent_id in computers:
            continue
        try:
            slug = normalize_slug(item.get('slug'))
        except ValueError:
            continue
        computer = {'agent_id': agent_id, 'slug': slug}
        for field, limit in (('alias', 48), ('agent_name', 96)):
            value = item.get(field)
            if isinstance(value, str) and (not value or value.isprintable()):
                computer[field] = value.strip()[:limit]
        relay_url = item.get('relay_url')
        if relay_url is not None and relay_url != '':
            if not isinstance(relay_url, str) or len(relay_url) > 256 or not relay_url.isprintable():
                continue
            try:
                if urlsplit(relay_url).username is not None:
                    continue
                computer['relay_url'] = RelayEndpoint(relay_url, allow_insecure_loopback=True).pair_origin
            except ValueError:
                continue
        paired_at = item.get('paired_at')
        if type(paired_at) in (int, float) and 0 < paired_at <= 1e13:
            computer['paired_at'] = paired_at
        computers[agent_id] = computer
        if len(computers) == _MAX_KNOWN_COMPUTERS:
            break
    return list(computers.values())


def can_sync_private_ui_preferences(handler):
    principal = handler.current_principal()
    return (principal.authenticated and principal.kind != 'share_guest'
            and (principal.is_local or principal.kind == 'remote_device'))


def normalize_last_team_preset_id(raw):
    if raw is None:
        return ''
    if not isinstance(raw, str) or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in raw):
        raise ValueError('last_team_preset_id')
    value = raw.strip()
    if len(value) > 128:
        raise ValueError('last_team_preset_id')
    return value


def normalize_quick_links(raw):
    if not isinstance(raw, list) or len(raw) > 12:
        raise ValueError('quick_links')
    links = []
    ids = set()
    for item in raw:
        if not isinstance(item, dict) or item.keys() - {'id', 'label', 'url'}:
            raise ValueError('quick_links')
        label, url = item.get('label'), item.get('url')
        label = ' '.join(label.split()) if isinstance(label, str) else ''
        if not 1 <= len(label) <= 32 or re.search(r'[\ud800-\udfff]', label):
            raise ValueError('quick_links.label')
        if (not isinstance(url, str) or len(url) > 2048
                or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or 0xD800 <= ord(ch) <= 0xDFFF
                       for ch in url)):
            raise ValueError('quick_links.url')
        try:
            parts = urlsplit(url)
            valid_url = parts.scheme.lower() in ('http', 'https') and parts.netloc
        except ValueError:
            valid_url = False
        if not valid_url:
            raise ValueError('quick_links.url')
        link = {'label': label, 'url': url}
        if 'id' in item:
            link_id = item['id']
            if not isinstance(link_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', link_id) or link_id in ids:
                raise ValueError('quick_links.id')
            ids.add(link_id)
            link['id'] = link_id
        links.append(link)
    for index, link in enumerate(links):
        if 'id' in link:
            continue
        seed = json.dumps([link['label'], link['url'], index]).encode('ascii')
        stem = 'ql_' + sha256(seed).hexdigest()[:12]
        link_id = stem
        suffix = 0
        while link_id in ids:
            suffix += 1
            link_id = f'{stem}_{suffix}'
        ids.add(link_id)
        link['id'] = link_id
    return links


def _merge_known_computers(preferred, previous):
    combined = {item['agent_id']: dict(item) for item in preferred}
    for item in previous:
        combined[item['agent_id']] = {**item, **combined.get(item['agent_id'], {})}
    return list(combined.values())[:_MAX_KNOWN_COMPUTERS]


def _file_persist_lock(board):
    return vars(board).setdefault('_file_persist_lock', threading.Lock())


def _persist_session_json(path, value, *, ensure_ascii=False):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        existing = path.lstat()
        if not stat.S_ISREG(existing.st_mode) or existing.st_uid != os.getuid():
            raise PermissionError(f'refusing unsafe {path.stem} target')
    except FileNotFoundError:
        pass
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp')
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    descriptor = os.open(temporary, flags, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
            descriptor = -1
            json.dump(value, output, ensure_ascii=ensure_ascii)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    except BaseException:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _peer_file_stamp(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_mtime_ns, info.st_size, info.st_ino, info.st_ctime_ns


def _load_local_peers(board):
    store = PeerStore(paths.DATA_DIR)
    path = store._path()
    lock = vars(board).setdefault('_ui_peer_cache_lock', threading.Lock())
    with lock:
        try:
            stamp = _peer_file_stamp(path)
            cached = getattr(board, '_ui_peer_cache', None)
            if cached is not None and cached[:2] == (path, stamp):
                return cached[2]
            peers = normalize_known_computers(store.load())
            if _peer_file_stamp(path) == stamp:
                board._ui_peer_cache = (path, stamp, peers)
        except (OSError, StorageError):
            return []
    return peers


def _load_stored_ui_preferences(board):
    """Read the persisted preferences independently of the current local peer bindings."""
    prefs_path = paths.DATA_DIR / UI_PREFERENCES_FILENAME
    with board.lock:
        prefs = getattr(board, 'ui_preferences', None)
        loaded_path = getattr(board, '_ui_preferences_path', None)
        if prefs is not None and loaded_path == prefs_path:
            return prefs
    prefs = {'computer_order': [], 'computer_order_updated_at': 0, 'known_computers': [],
             'quick_links': [], 'quick_links_updated_at': 0,
             'last_team_preset_id': '', 'last_team_preset_updated_at': 0}
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    fd = -1
    try:
        fd = os.open(str(prefs_path), flags)
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_size <= 256 * 1024:
            with os.fdopen(fd, 'r', encoding='utf-8') as handle:
                fd = -1
                raw = json.load(handle)
            if isinstance(raw, dict):
                order = normalize_computer_order(raw.get('computer_order'))
                raw_ts = raw.get('computer_order_updated_at', 0)
                ts = int(raw_ts) if type(raw_ts) in (int, float) and 0 < raw_ts <= 1e15 else 0
                known = raw.get('known_computers')
                prefs.update({
                    'computer_order': order,
                    'computer_order_updated_at': ts,
                    'known_computers': normalize_known_computers(known) if isinstance(known, list) else [],
                })
                try:
                    prefs['quick_links'] = normalize_quick_links(raw.get('quick_links', []))
                except ValueError:
                    pass
                else:
                    ts = raw.get('quick_links_updated_at', 0)
                    if type(ts) is int and 0 <= ts <= 10**15:
                        prefs['quick_links_updated_at'] = ts
                try:
                    prefs['last_team_preset_id'] = normalize_last_team_preset_id(raw.get('last_team_preset_id'))
                except ValueError:
                    pass
                else:
                    ts = raw.get('last_team_preset_updated_at', 0)
                    if type(ts) is int and 0 <= ts <= 10**15:
                        prefs['last_team_preset_updated_at'] = ts
    except (OSError, ValueError):
        pass
    finally:
        if fd >= 0:
            os.close(fd)
    with board.lock:
        if getattr(board, 'ui_preferences', None) is None or getattr(board, '_ui_preferences_path', None) != prefs_path:
            board.ui_preferences = prefs
            board._ui_preferences_path = prefs_path
        prefs = board.ui_preferences
        return prefs


def load_ui_preferences(board, *, include_known_computers=True, include_quick_links=None):
    prefs = _load_stored_ui_preferences(board)
    result = {
        'computer_order': list(prefs['computer_order']),
        'computer_order_updated_at': prefs['computer_order_updated_at'],
    }
    if include_known_computers:
        result['last_team_preset_id'] = prefs.get('last_team_preset_id', '')
        result['last_team_preset_updated_at'] = prefs.get('last_team_preset_updated_at', 0)
        local_peers = _load_local_peers(board)
        result['known_computers'] = _merge_known_computers(local_peers, prefs.get('known_computers', []))
    if include_quick_links is None:
        include_quick_links = include_known_computers
    if include_quick_links:
        result['quick_links'] = [dict(link) for link in prefs.get('quick_links', [])]
        result['quick_links_updated_at'] = prefs.get('quick_links_updated_at', 0)
    return result


def save_ui_preferences(
    board, computer_order=_UI_PREF_UNSET, computer_order_updated_at=None, known_computers=_UI_PREF_UNSET,
    quick_links=_UI_PREF_UNSET, last_team_preset_id=_UI_PREF_UNSET,
):
    """Persist interface preferences and notify watching streams."""
    if computer_order is not _UI_PREF_UNSET:
        order = normalize_computer_order(computer_order)
        if computer_order_updated_at is None:
            incoming_ts = int(time.time() * 1000)
        elif type(computer_order_updated_at) in (int, float) and 0 < computer_order_updated_at <= 1e15:
            incoming_ts = int(computer_order_updated_at)
        else:
            raise ValueError('computer_order_updated_at')
    known = normalize_known_computers(known_computers) if known_computers is not _UI_PREF_UNSET else []
    links = normalize_quick_links(quick_links) if quick_links is not _UI_PREF_UNSET else None
    preset_id = (normalize_last_team_preset_id(last_team_preset_id)
                 if last_team_preset_id is not _UI_PREF_UNSET else _UI_PREF_UNSET)
    prefs_path = paths.DATA_DIR / UI_PREFERENCES_FILENAME
    with _file_persist_lock(board):
        current = _load_stored_ui_preferences(board)
        next_prefs = dict(current)
        if computer_order is not _UI_PREF_UNSET and incoming_ts >= current['computer_order_updated_at']:
            next_prefs.update(computer_order=order, computer_order_updated_at=incoming_ts)
        if known:
            next_prefs['known_computers'] = _merge_known_computers(known, current.get('known_computers', []))
        if links is not None and links != current.get('quick_links', []):
            next_prefs.update(quick_links=links, quick_links_updated_at=max(
                int(time.time() * 1000), current.get('quick_links_updated_at', 0) + 1))
        if preset_id is not _UI_PREF_UNSET and preset_id != current.get('last_team_preset_id', ''):
            next_prefs.update(last_team_preset_id=preset_id, last_team_preset_updated_at=max(
                int(time.time() * 1000), current.get('last_team_preset_updated_at', 0) + 1))
        if next_prefs == current:
            return False
        _persist_session_json(prefs_path, next_prefs)
        with board.lock:
            board.ui_preferences = next_prefs
            board._ui_preferences_path = prefs_path
    events = getattr(board, 'events', None)
    if events is not None:
        with events:
            board.event_seq = getattr(board, 'event_seq', 0) + 1
            events.notify_all()
    return True


def normalize_custom_title(raw):
    if raw is None:
        return ''
    if not isinstance(raw, str):
        raise ValueError('title')
    return ' '.join(raw.split())[:120]


def _has_sensitive_url_params(segment):
    if not segment:
        return False
    for param_key, _ in parse_qsl(segment, keep_blank_values=True):
        lowered = param_key.lower()
        if any(word in lowered for word in _TOPIC_SOURCE_URL_SENSITIVE_PARAMS):
            return True
    return False


def normalize_topic_source_url(raw):
    if raw == '':
        return None
    if (len(raw) > _TOPIC_SOURCE_URL_MAX_LEN
            or any(ch.isspace() or ord(ch) < 32 or 127 <= ord(ch) <= 159 or 0xD800 <= ord(ch) <= 0xDFFF
                   for ch in raw)):
        raise ValueError('invalid source_url')
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise ValueError('invalid source_url') from exc
    if (parts.scheme.lower() not in ('http', 'https')
            or not parts.netloc or not parts.hostname
            or parts.username is not None or parts.password is not None):
        raise ValueError('invalid source_url')
    if _has_sensitive_url_params(parts.query) or ('=' in parts.fragment and _has_sensitive_url_params(parts.fragment.lstrip('?#'))):
        raise ValueError('invalid source_url')
    return raw


def normalize_topic_field(key, raw):
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f'invalid {key}')
    if key in ('group_id', 'topic_key'):
        cleaned = raw.strip()
        if not cleaned:
            return None
        if not _TOPIC_KEY_RE.fullmatch(cleaned):
            raise ValueError(f'invalid {key}')
        return cleaned
    if key == 'source_kind':
        cleaned = raw.strip().lower()
        if not cleaned:
            return None
        if cleaned not in TOPIC_SOURCE_KINDS:
            raise ValueError('invalid source_kind')
        return cleaned
    if key == 'source_url':
        return normalize_topic_source_url(raw)
    limit = 280 if key == 'summary_one_liner' else 120
    cleaned = ' '.join(raw.split())[:limit]
    return cleaned or None


def normalize_topic_patch(raw, *, require_any=False):
    if not isinstance(raw, dict):
        raise ValueError('topic payload must be an object')
    patch = {}
    for key in TOPIC_FIELDS:
        if key in raw:
            patch[key] = normalize_topic_field(key, raw[key])
    if require_any and not patch:
        raise ValueError('at least one topic field is required')
    return patch


def extract_launch_topic_patch(payload):
    if not isinstance(payload, dict):
        return {}
    patch = normalize_topic_patch(payload, require_any=False)
    return {key: value for key, value in patch.items() if value is not None}


def _clean_stored_topic_entry(raw):
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key in TOPIC_FIELDS:
        if key in raw:
            try:
                value = normalize_topic_field(key, raw[key])
            except ValueError:
                continue
            if value is not None:
                out[key] = value
    return out


def load_session_topics(board):
    """Return the in-memory {session_id: topic_meta_dict} map on `board`, lazily loaded from disk."""
    topics_path = paths.DATA_DIR / SESSION_TOPICS_FILENAME
    with board.lock:
        topics = getattr(board, 'session_topics', None)
        loaded_path = getattr(board, '_session_topics_path', None)
        if topics is not None and loaded_path == topics_path:
            return {sid: dict(val) for sid, val in topics.items() if isinstance(val, dict)}
    topics = {}
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    fd = -1
    try:
        fd = os.open(str(topics_path), flags)
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_size <= 8 * 1024 * 1024:
            with os.fdopen(fd, 'r', encoding='utf-8') as handle:
                fd = -1
                raw = json.load(handle)
            if isinstance(raw, dict):
                for sid, val in raw.items():
                    if isinstance(sid, str):
                        cleaned = _clean_stored_topic_entry(val)
                        if cleaned:
                            topics[sid] = cleaned
    except (OSError, ValueError):
        topics = {}
    finally:
        if fd >= 0:
            os.close(fd)
    with board.lock:
        if getattr(board, 'session_topics', None) is None or getattr(board, '_session_topics_path', None) != topics_path:
            board.session_topics = topics
            board._session_topics_path = topics_path
        current = board.session_topics
        return {sid: dict(val) for sid, val in current.items() if isinstance(val, dict)}


def set_session_topic(board, session_id, raw_patch, *, require_existing=True):
    """Merge lightweight group/topic metadata for a session and persist atomically."""
    patch = normalize_topic_patch(raw_patch, require_any=require_existing)
    if not patch:
        existing = load_session_topics(board).get(session_id, {})
        return True, {key: existing.get(key) for key in TOPIC_FIELDS}
    topics_path = paths.DATA_DIR / SESSION_TOPICS_FILENAME
    with _file_persist_lock(board):
        with board.lock:
            if require_existing and session_id not in board.sessions:
                return False, None
        topics = load_session_topics(board)
        merged = dict(topics.get(session_id) or {})
        for key, value in patch.items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        if merged:
            topics[session_id] = merged
        else:
            topics.pop(session_id, None)
        _persist_session_json(topics_path, topics)
        with board.lock:
            if merged:
                board.session_topics[session_id] = dict(merged)
            else:
                board.session_topics.pop(session_id, None)
    events = getattr(board, 'events', None)
    if events is not None:
        with events:
            board.event_seq = getattr(board, 'event_seq', 0) + 1
            events.notify_all()
    return True, {key: merged.get(key) for key in TOPIC_FIELDS}


def apply_topic_fields(target, meta):
    if not isinstance(meta, dict) or not meta:
        return target
    for key in TOPIC_FIELDS:
        value = meta.get(key)
        if value:
            target[key] = value
    return target


def build_recent_topics(sessions, *, group_id=None, source_kind=None, limit=20, include_archived=False):
    """Return lightweight recent topic directory rows without concatenating session transcripts."""
    filtered = []
    for task in sessions:
        if not isinstance(task, dict) or task.get('is_repo_integrator'):
            continue
        if not include_archived and task.get('board_archived'):
            continue
        if group_id is not None and task.get('group_id') != group_id:
            continue
        if source_kind is not None and task.get('source_kind') != source_kind:
            continue
        updated_at = task.get('updated_at') or task.get('last_activity_at') or task.get('created_at') or 0
        filtered.append((float(updated_at) if isinstance(updated_at, (int, float)) else 0.0, task))
    filtered.sort(key=lambda pair: (pair[0], str(pair[1].get('session_id') or '')), reverse=True)
    cap = max(1, min(100, int(limit)))
    items = []
    for updated_at, task in filtered[:cap]:
        items.append({
            'session_id': task.get('session_id'),
            'topic_title': task.get('topic_title') or task.get('custom_title') or task.get('title') or '',
            'topic_key': task.get('topic_key') or None,
            'summary_one_liner': task.get('summary_one_liner') or None,
            'status': task.get('status') or 'unknown',
            'updated_at': updated_at,
        })
    return items


def load_custom_titles(board):
    """Return the in-memory {session_id: custom_title} map on `board`, lazily loaded from disk."""
    titles_path = paths.DATA_DIR / CUSTOM_TITLES_FILENAME
    with board.lock:
        titles = getattr(board, 'custom_titles', None)
        loaded_path = getattr(board, '_custom_titles_path', None)
        if titles is not None and loaded_path == titles_path:
            return dict(titles)
    titles = {}
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    fd = -1
    try:
        fd = os.open(str(titles_path), flags)
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_size <= 4 * 1024 * 1024:
            with os.fdopen(fd, 'r', encoding='utf-8') as handle:
                fd = -1
                raw = json.load(handle)
            if isinstance(raw, dict):
                for sid, val in raw.items():
                    if isinstance(sid, str) and isinstance(val, str):
                        cleaned = ' '.join(val.split())[:120]
                        if cleaned:
                            titles[sid] = cleaned
    except (OSError, ValueError):
        titles = {}
    finally:
        if fd >= 0:
            os.close(fd)
    with board.lock:
        if getattr(board, 'custom_titles', None) is None or getattr(board, '_custom_titles_path', None) != titles_path:
            board.custom_titles = titles
            board._custom_titles_path = titles_path
        titles = board.custom_titles
        return dict(titles)


def set_custom_session_title(board, session_id, title):
    """Persist a board-only custom title for an observed session and advance `event_seq` for live sync."""
    normalized = normalize_custom_title(title)
    titles_path = paths.DATA_DIR / CUSTOM_TITLES_FILENAME
    with _file_persist_lock(board):
        with board.lock:
            task = board.sessions.get(session_id)
            if task is None:
                return False, None, ''
            auto_title = task.get('title') or ''
        titles = load_custom_titles(board)
        if normalized:
            titles[session_id] = normalized
        else:
            titles.pop(session_id, None)
        _persist_session_json(titles_path, titles)
        with board.lock:
            # Retain the event-tracking map and mark only the changed session.
            if normalized:
                board.custom_titles[session_id] = normalized
            else:
                board.custom_titles.pop(session_id, None)
        custom_title = normalized or None
    events = getattr(board, 'events', None)
    if events is not None:
        with events:
            board.event_seq = getattr(board, 'event_seq', 0) + 1
            events.notify_all()
    effective_title = custom_title or auto_title
    if effective_title and not os.environ.get('TATAI_TEST_GUARD_LOG'):
        _schedule_codex_title_sync(board, session_id, effective_title)
    return True, custom_title, auto_title


def _schedule_codex_title_sync(board, session_id, display_title):
    """Best-effort async sync of Codex App thread titles when a board session is renamed."""
    clean_base = ' '.join(str(display_title or '').split())[:120]
    if not clean_base or not session_id:
        return

    def _run():
        try:
            from tatai.core import team_orchestrator, teams
            requests = []
            seen_threads = set()
            with board.lock:
                task = dict(board.sessions.get(session_id) or {})
            if (task.get('provider') or 'codex') == 'codex' and not task.get('virtual_team_root'):
                native = str(task.get('native_session_id') or session_id).strip()
                if native and native not in seen_threads:
                    seen_threads.add(native)
                    requests.append(('thread/name/set', {'threadId': native, 'name': clean_base}))
            team_info = teams.get_team_session(session_id, allow_migration=False)
            if isinstance(team_info, dict):
                roles_by_id = {r['id']: r for r in teams.active_roles(team_info.get('config') or {})}
                for bind_key, worker in (team_info.get('workers') or {}).items():
                    if not isinstance(worker, dict):
                        continue
                    if (worker.get('provider') or '').strip().lower() != 'codex':
                        continue
                    wsid = str(worker.get('worker_session_id') or '').strip()
                    if not wsid or wsid == session_id:
                        continue
                    native = str(worker.get('native_session_id') or wsid).strip()
                    if not native or native in seen_threads:
                        continue
                    seen_threads.add(native)
                    base_id = teams.base_role_id(bind_key)
                    role = roles_by_id.get(base_id) or {'id': base_id, 'mention': base_id, 'name': base_id}
                    aligned = team_orchestrator._format_worker_app_title(
                        board, session_id, role, binding_role_id=bind_key,
                        board_title_override=clean_base, max_len=120,
                    )
                    requests.append(('thread/name/set', {'threadId': native, 'name': aligned}))
            if requests:
                query_app_server(requests, timeout=10)
        except Exception:
            pass

    try:
        threading.Thread(target=_run, daemon=True, name='sync-codex-titles').start()
    except RuntimeError:
        pass


def load_pinned_sessions(board):
    """Return the in-memory {session_id: pinned_at} map on `board`, lazily loaded from disk."""
    pinned_path = paths.DATA_DIR / PINNED_SESSIONS_FILENAME
    with board.lock:
        marks = getattr(board, 'pinned_sessions', None)
        loaded_path = getattr(board, '_pinned_sessions_path', None)
        if marks is not None and loaded_path == pinned_path:
            return dict(marks)
    marks = {}
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    fd = -1
    try:
        fd = os.open(str(pinned_path), flags)
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_size <= 4 * 1024 * 1024:
            with os.fdopen(fd, 'r', encoding='utf-8') as handle:
                fd = -1
                raw = json.load(handle)
            if isinstance(raw, dict):
                marks = {
                    sid: float(ts)
                    for sid, ts in raw.items()
                    if isinstance(sid, str) and isinstance(ts, (int, float)) and not isinstance(ts, bool)
                }
    except (OSError, ValueError):
        marks = {}
    finally:
        if fd >= 0:
            os.close(fd)
    with board.lock:
        if getattr(board, 'pinned_sessions', None) is None or getattr(board, '_pinned_sessions_path', None) != pinned_path:
            board.pinned_sessions = marks
            board._pinned_sessions_path = pinned_path
        marks = board.pinned_sessions
        return dict(marks)


def set_pinned_session(board, session_id, pinned):
    """Persist pin state for an observed session and advance `event_seq` for live cross-device sync."""
    pinned_path = paths.DATA_DIR / PINNED_SESSIONS_FILENAME
    with _file_persist_lock(board):
        with board.lock:
            if session_id not in board.sessions:
                return False, None
        marks = load_pinned_sessions(board)
        if pinned:
            ts = marks.get(session_id)
            if not isinstance(ts, (int, float)):
                ts = time.time()
            marks[session_id] = float(ts)
        else:
            marks.pop(session_id, None)
            ts = None
        _persist_session_json(pinned_path, marks, ensure_ascii=True)
        with board.lock:
            board.pinned_sessions = marks
    events = getattr(board, 'events', None)
    if events is not None:
        with events:
            board.event_seq = getattr(board, 'event_seq', 0) + 1
            events.notify_all()
    return True, ts


class SessionHandlers:
    """Session list side: projects, image uploads, read and archive marks, dismissing outbox entries."""

    def handle_session_search(self):
        if self.current_principal().kind == 'share_guest':
            self.send_json(403, {'error': 'forbidden'})
            return
        try:
            raw = urlsplit(self.path).query
            if re.search(r'%(?![0-9A-Fa-f]{2})', raw):
                raise ValueError
            params = parse_qs(raw, keep_blank_values=True, strict_parsing=True, errors='strict', max_num_fields=3)
            if any(key not in {'q', 'limit', 'include_archived'} or len(values) != 1
                   for key, values in params.items()):
                raise ValueError
            query = params.get('q', [''])[0]
            raw_limit = params.get('limit', ['50'])[0]
            archived = params.get('include_archived', ['0'])[0]
            if (len(query.strip()) > 200 or any(char in query for char in '\x00\r\n')
                    or not re.fullmatch(r'[0-9]+', raw_limit)
                    or archived not in {'0', '1', 'true', 'false'}):
                raise ValueError
            limit = int(raw_limit)
            if not 1 <= limit <= 200:
                raise ValueError
        except ValueError:
            self.send_json(400, {'error': '会话搜索参数无效'})
            return
        self.send_json(200, search_sessions(self.server, query, limit=limit, include_archived=archived in {'1', 'true'}))

    def handle_projects(self):
        try:
            chat = chat_folder()
            projects = []
            cursor = None
            for _ in range(20):
                params = {'limit': 100}
                if cursor:
                    params['cursor'] = cursor
                result = query_app_server([('project/list', params)], experimental=True)[0]
                if 'error' in result:
                    raise RuntimeError(result['error'])
                for item in result.get('data', []):
                    roots = item.get('roots') or []
                    root = next((x.get('path') for x in roots if isinstance(x, dict) and isinstance(x.get('path'), str)), None)
                    if root and os.path.isdir(root) and root != chat:  # the chat folder has its own option
                        projects.append({'projectId': item['id'], 'name': item.get('name') or Path(root).name, 'rootPath': root, 'isGitRepository': os.path.exists(os.path.join(root, '.git'))})
                cursor = result.get('nextCursor')
                if not cursor:
                    break
            self.send_json(200, {'projects': projects})
        except Exception as exc:
            self.send_json(503, {'error': f'暂时无法读取项目：{str(exc)[:300]}'})

    def handle_image_upload(self, session_id, draft=False):
        if not draft:
            with self.server.lock:
                known = session_id in self.server.sessions
            if not known:
                self.send_json(404, {'error': '任务未被看板收录'})
                return
        if not self.valid_write_origin():
            self.send_json(403, {'error': '来源无效'})
            return
        content_type = self.headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
        media_format = IMAGE_FORMATS.get(content_type) or VIDEO_FORMATS.get(content_type)
        video = content_type in VIDEO_FORMATS
        if media_format is None:
            self.close_connection = True
            self.send_json(415, {'error': '请选择 JPEG、PNG、WebP、GIF、HEIC 图片或 MP4、MOV、WebM、M4V 视频'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            length = 0
        limit = MAX_VIDEO_BYTES if video else MAX_IMAGE_BYTES
        if not 0 < length <= limit:
            self.close_connection = True
            self.send_json(413, {'error': '单个视频不能超过 64 MB' if video else '单张图片不能超过 8 MB'})
            return
        if draft:
            prune_drafts()
        directory = (paths.DRAFTS_DIR if draft else paths.UPLOADS_DIR) / session_id
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if draft and sum(bool(UPLOADED_MEDIA_PATH_RE.fullmatch(
                f'/api/sessions/{session_id}/uploads/{item.name}')) for item in directory.iterdir()) >= MAX_MESSAGE_IMAGES * 2:
            self.close_connection = True
            self.send_json(413, {'error': (f'一次最多附 {MAX_MESSAGE_IMAGES} 个图片或视频' if video else f'一次最多附 {MAX_MESSAGE_IMAGES} 张图片')})
            return
        extension, valid = media_format
        image_id = secrets.token_urlsafe(18) + '.' + ('jpg' if extension == 'heic' else extension)
        image_path = directory / image_id
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as output:
                temp_path = Path(output.name)
                os.chmod(temp_path, 0o600)
                remaining = length
                prefix = bytearray()
                validated = False
                while remaining:
                    chunk = self.rfile.read(min(64 * 1024 if validated else 4096 - len(prefix), remaining))
                    if not chunk:
                        raise ValueError('incomplete media')
                    remaining -= len(chunk)
                    if not validated:
                        prefix.extend(chunk[:4096 - len(prefix)])
                        if len(prefix) >= 4096 or remaining == 0:
                            if not valid(bytes(prefix)):
                                raise ValueError('invalid media')
                            validated = True
                    output.write(chunk)
            if extension == 'heic':
                subprocess.run(['/usr/bin/sips', '-s', 'format', 'jpeg', str(temp_path), '--out', str(image_path)],
                               check=True, capture_output=True, timeout=30)
                os.chmod(image_path, 0o600)
                with image_path.open('rb') as converted:
                    if image_path.stat().st_size > MAX_IMAGE_BYTES or not converted.read(3).startswith(b'\xff\xd8\xff'):
                        raise ValueError('converted image invalid')
            else:
                os.replace(temp_path, image_path)
        except (OSError, subprocess.SubprocessError, ValueError):
            image_path.unlink(missing_ok=True)
            self.close_connection = True
            error = 'HEIC 图片转换失败，请改用 JPEG' if extension == 'heic' else ('视频内容无效' if video else '图片内容无效')
            self.send_json(400, {'error': error})
            return
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
        response = {'image_id': image_id, 'url': f'/api/sessions/{session_id}/uploads/{image_id}',
                    'kind': 'video' if video else 'image', 'size': length}
        if video:
            meta = process_uploaded_video(image_path)
            if image_path.with_suffix('.poster.jpg').is_file():
                response['poster_url'] = f'/api/sessions/{session_id}/uploads/{image_path.stem}.poster.jpg'
            for key in ('duration', 'width', 'height'):
                if key in meta:
                    response[key] = meta[key]
        self.send_json(201, response)

    def handle_read(self, session_id):
        try:
            payload = self.read_browser_json(1024)
            if isinstance(payload, dict) and 'custom_title' in payload:
                known, custom_title, auto_title = set_custom_session_title(
                    self.server, session_id, payload['custom_title']
                )
                if not known:
                    self.send_json(404, {'error': 'task not observed'})
                    return
                if payload.get('mark_read', True) is not False:
                    self.server.mark_read(session_id)
                self.send_json(200, {
                    'ok': True,
                    'title': custom_title or auto_title,
                    'custom_title': custom_title,
                    'auto_title': auto_title,
                })
                return
            known = self.server.mark_read(session_id)
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {'error': 'invalid request'})
            return
        self.send_json(200 if known else 404, {'ok': True} if known else {'error': 'task not observed'})

    def handle_title(self, session_id):
        try:
            payload = self.read_browser_json(1024)
            if not isinstance(payload, dict) or 'title' not in payload:
                raise ValueError('title')
            known, custom_title, auto_title = set_custom_session_title(
                self.server, session_id, payload['title']
            )
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {'error': 'invalid request'})
            return
        if not known:
            self.send_json(404, {'error': 'task not observed'})
            return
        self.send_json(200, {
            'ok': True,
            'title': custom_title or auto_title,
            'custom_title': custom_title,
            'auto_title': auto_title,
        })

    def handle_session_topic(self, session_id):
        if self.current_principal().kind == 'share_guest':
            self.send_json(403, {'error': 'forbidden'})
            return
        try:
            payload = self.read_browser_json(4096)
            known, topic = set_session_topic(self.server, session_id, payload, require_existing=True)
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json(400, {'error': str(exc)[:200] or 'invalid request'})
            return
        if not known:
            self.send_json(404, {'error': 'task not observed'})
            return
        self.send_json(200, {'ok': True, 'session_id': session_id, 'topic': topic})

    def handle_archive(self, session_id):
        try:
            payload = self.read_browser_json(1024)
            archived = payload.get('archived') if isinstance(payload, dict) else None
            if not isinstance(archived, bool):
                raise ValueError('archived')
            known = self.server.set_archived(session_id, archived)
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {'error': 'invalid request'})
            return
        self.send_json(200 if known else 404, {'ok': True, 'archived': archived} if known else {'error': 'task not observed'})

    def handle_pin_session(self, session_id):
        try:
            payload = self.read_browser_json(1024)
            pinned = payload.get('pinned') if isinstance(payload, dict) else None
            if not isinstance(pinned, bool):
                raise ValueError('pinned')
            known, pinned_at = set_pinned_session(self.server, session_id, pinned)
        except PermissionError:
            self.send_json(403, {'error': 'origin'})
            return
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            self.send_json(400, {'error': 'invalid request'})
            return
        if not known:
            self.send_json(404, {'error': 'task not observed'})
            return
        body = {'ok': True, 'pinned': pinned}
        if pinned and pinned_at is not None:
            body['pinned_at'] = pinned_at
        self.send_json(200, body)

    def _handle_dismiss_outbox(self, session_id, dismiss_id):
        if not isinstance(dismiss_id, str) or not re.fullmatch('[A-Za-z0-9_.:-]{1,120}', dismiss_id):
            self.send_json(400, {'error': '无效的追问 ID'})
            return
        with self.server.lock:
            known = session_id in self.server.sessions
            state = self.server.followups.get(session_id) if known else None
            in_mem_match = bool(
                state and (
                    state.get('client_request_id') == dismiss_id
                    or _synthetic_followup_id(session_id, state) == dismiss_id
                )
            )
            in_mem_active = bool(
                in_mem_match and state.get('status') in {'waiting_session', 'waiting_relay', 'starting', 'running', 'needs_approval'}
            )
        if not known:
            self.send_json(404, {'error': '任务未被看板收录'})
            return
        if in_mem_active:
            self.send_json(409, {'error': '只能移除失败或已取消的追问'})
            return
        outcome = followup_outbox.dismiss(session_id, dismiss_id)
        if outcome == 'active':
            self.send_json(409, {'error': '只能移除失败或已取消的追问'})
            return
        if in_mem_match:
            with self.server.lock:
                state = self.server.followups.get(session_id)
                if state and (
                    state.get('client_request_id') == dismiss_id
                    or _synthetic_followup_id(session_id, state) == dismiss_id
                ) and state.get('status') in {'failed', 'canceled'}:
                    state.update(status='dismissed', error=None, notice=None, dismissed=True, updated_at=time.time())
        self.send_json(200, {'ok': True, 'dismissed': dismiss_id})

    def _session_file_preview_context(self, session_id):
        with self.server.lock:
            task = self.server.sessions.get(session_id)
            task_snap = dict(task) if task else None
        if task_snap is None:
            return None, None
        from tatai.web.handlers.worktree import bound_worktree
        worktree = bound_worktree(self.server, session_id)
        if worktree:
            task_snap['cwd'] = worktree['worktree_path']
        child_ids = []
        cont = cli_continuations.get(session_id)
        if cont:
            if isinstance(cont.get('active_cli_id'), str) and cont['active_cli_id']:
                child_ids.append(cont['active_cli_id'])
            for entry in cont.get('cli_chain') or ():
                cid = entry.get('cli_id') if isinstance(entry, dict) else None
                if isinstance(cid, str) and cid and cid not in child_ids:
                    child_ids.append(cid)
        return task_snap, child_ids

    def handle_file_preview(self, session_id):
        task_snap, child_ids = self._session_file_preview_context(session_id)
        if task_snap is None:
            self.send_json(404, {'error': 'task not observed'})
            return
        query = parse_qs(urlsplit(self.path).query)
        raw_path = (query.get('path') or [''])[0]
        raw_base = (query.get('base') or [''])[0] or None
        try:
            resolved, line_start, line_end = file_preview.resolve_preview_path(
                raw_path,
                task_snap,
                base=raw_base,
                child_native_ids=child_ids,
                gemini_home=antigravity_sessions.GEMINI_HOME,
                uploads_dir=paths.UPLOADS_DIR,
                data_dir=paths.DATA_DIR,
            )
            roots_info = file_preview.session_roots(
                task_snap,
                child_native_ids=child_ids,
                gemini_home=antigravity_sessions.GEMINI_HOME,
                uploads_dir=paths.UPLOADS_DIR,
            )
            payload = file_preview.build_preview_payload(
                resolved,
                session_id,
                line_start=line_start,
                line_end=line_end,
                allowed_roots=roots_info['allowed_roots'],
                data_dir=paths.DATA_DIR,
            )
        except ValueError as exc:
            self.send_json(400, {'error': str(exc) or '无效的文件路径'})
            return
        except PermissionError as exc:
            self.send_json(403, {'error': str(exc) or '不允许预览此路径'})
            return
        except FileNotFoundError as exc:
            self.send_json(404, {'error': str(exc) or '文件或目录不存在'})
            return
        except OSError as exc:
            self.send_json(500, {'error': f'读取文件失败：{str(exc)[:200]}'})
            return
        self.send_json(200, payload)

    def handle_file_raw(self, session_id):
        task_snap, child_ids = self._session_file_preview_context(session_id)
        if task_snap is None:
            self.send_error(404)
            return
        query = parse_qs(urlsplit(self.path).query)
        raw_path = (query.get('path') or [''])[0]
        raw_base = (query.get('base') or [''])[0] or None
        download = (query.get('download') or [''])[0] in {'1', 'true', 'yes'}
        try:
            resolved, _, _ = file_preview.resolve_preview_path(
                raw_path,
                task_snap,
                base=raw_base,
                child_native_ids=child_ids,
                gemini_home=antigravity_sessions.GEMINI_HOME,
                uploads_dir=paths.UPLOADS_DIR,
                data_dir=paths.DATA_DIR,
            )
            data, content_type, extra_headers = file_preview.read_raw_file(resolved, download=download)
        except (ValueError, IsADirectoryError) as exc:
            self.send_json(400, {'error': str(exc) or '无效的文件路径'})
            return
        except PermissionError as exc:
            self.send_json(403, {'error': str(exc) or '不允许预览此路径'})
            return
        except FileNotFoundError as exc:
            self.send_json(404, {'error': str(exc) or '文件不存在'})
            return
        except OverflowError as exc:
            self.send_json(413, {'error': str(exc) or '文件过大'})
            return
        except OSError as exc:
            self.send_json(500, {'error': f'读取文件失败：{str(exc)[:200]}'})
            return
        base_type = (content_type or '').split(';', 1)[0].strip().lower()
        ext = resolved.suffix.lower()
        is_remote = self.current_principal().kind in {'remote_device', 'share_guest'}
        compressible = (
            base_type.startswith('text/')
            or base_type in {
                'application/json', 'application/javascript', 'application/xml',
                'application/xhtml+xml', 'image/svg+xml',
            }
            or ext in {
                '.html', '.htm', '.svg', '.json', '.jsonl', '.md', '.markdown', '.txt', '.log',
                '.csv', '.tsv', '.xml', '.yaml', '.yml', '.toml', '.ini', '.conf', '.cfg',
                '.js', '.mjs', '.cjs', '.ts', '.tsx', '.jsx', '.css', '.scss', '.py', '.go',
                '.java', '.kt', '.swift', '.rs', '.c', '.h', '.cpp', '.sh', '.sql', '.diff', '.patch',
            }
        )
        if not download and compressible:
            self.send_cached_bytes(
                data, content_type, cache='private, max-age=0, must-revalidate',
                extra_headers=extra_headers, compress=True,
            )
        elif not download and base_type.startswith('image/'):
            from tatai.core.image_preview import maybe_optimize_remote_image
            out_data, out_type = maybe_optimize_remote_image(data, content_type, remote=is_remote)
            self.send_cached_bytes(
                out_data, out_type, cache='private, max-age=0, must-revalidate', extra_headers=extra_headers,
            )
        else:
            self.send_bytes(200, data, content_type, extra_headers=extra_headers)
