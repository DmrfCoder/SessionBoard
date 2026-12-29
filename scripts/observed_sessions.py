"""Persist only this board's observed conversation display metadata."""
from contextlib import contextmanager
import fcntl
import json
import math
import os
from pathlib import Path
import re
import secrets
import sys

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)

from tatai.hosts.origins import resolve_session_origin
from tatai.storage.stores import read_observed_session as _db_read_one
from tatai.storage.stores import read_observed_sessions as _db_read_observed
from tatai.storage.stores import upsert_observed_sessions as _db_upsert_observed

STANDARD_FILENAME = 'observed-sessions.json'

SESSION_RE = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')
TEXT_FIELDS = {'title': 1000, 'cwd': 4096, 'project_name': 500, 'native_session_id': 100,
               'turn_id': 150, 'last_event': 150, 'model': 150, 'effort': 80,
               'desktop_local_id': 80, 'launch_id': 100}
NUMBER_FIELDS = {'created_at', 'updated_at', 'last_activity_at', 'last_turn_tokens',
                 'last_turn_duration_ms', 'total_tokens', 'prompt_at'}
BOOL_FIELDS = {'created_by_board', 'app_unread', 'status_pending', 'needs_input', 'idle_receive_capable',
               'is_team_root', 'is_team_worker'}
PLACEHOLDER_MODELS = frozenset({'synthetic', 'unknown', 'none', 'null', 'n/a', 'undefined'})

_IGNORED_BG_TITLE_RE = re.compile(
    r'^[<\[\s/]*(?:'
    r'(?:larkai|session[-_]board|tower)-(?:[a-z0-9_-]*-)?(?:extractor|probe|summarizer|summary|archiver)(?:-[a-z0-9_-]+)*'
    r'|TowerDirectVerify'
    r'|Tower\s+(?:会话目标蒸馏|方案前提质检)'
    r')[>\]\s/]*$',
    re.IGNORECASE,
)
_IGNORED_BG_PROMPT_RE = re.compile(
    r'(?:'
    r'^\s*(?:你是|You\s+are\s+(?:an?\s+)?)(?:问题档案|issue[- ]archive|problem[- ]archive)(?:的)?(?:整理器|提取器|总结器|归档器|extractor|summarizer)(?:[。，,:\s]|$)'
    r'|<\s*/?\s*(?:larkai|session[-_]board|tower)-(?:[a-z0-9_-]*-)?(?:extractor|probe|summarizer|summary|archiver)(?:-[a-z0-9_-]+)*\s*>'
    r'|<\s*/?\s*Tower\s+(?:会话目标蒸馏|方案前提质检)\s*>'
    r'|<session-tag>\s*(?:larkai|session[-_]board|tower)-[^<]*(?:extractor|probe|summarizer|archiver)'
    r')',
    re.IGNORECASE,
)


def is_ignored_background_session(row=None, *, title=None, extra_titles=(), prompt=None, created_by_board=False):
    """True for headless background archive-extractor / probe / summarizer jobs that should not pollute the board."""
    if created_by_board:
        return False
    if isinstance(row, dict):
        if row.get('created_by_board') or row.get('launch_id'):
            return False
    candidates_title = []
    candidates_prompt = []
    title_sources = [title, *(extra_titles or ()), (row or {}).get('title') if isinstance(row, dict) else None]
    for raw in title_sources:
        if isinstance(raw, str) and raw.strip():
            first = raw.strip().splitlines()[0].strip()
            candidates_title.append(first)
            candidates_prompt.append(raw.strip())
    for raw in (prompt, (row or {}).get('last_user_input') if isinstance(row, dict) else None):
        if isinstance(raw, str) and raw.strip():
            first = raw.strip().splitlines()[0].strip()
            candidates_title.append(first)
            candidates_prompt.append(raw.strip())
    for t in candidates_title:
        if _IGNORED_BG_TITLE_RE.fullmatch(t):
            return True
    for p in candidates_prompt:
        if _IGNORED_BG_PROMPT_RE.search(p):
            return True
    return False


def clean_model_name(value):
    """Return a real model identifier, or None for empty / synthetic placeholders."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or '<' in cleaned or '>' in cleaned or cleaned.lower() in PLACEHOLDER_MODELS:
        return None
    return cleaned[:150]


def metadata(row, *, restoring=False):
    """Discard transcripts, instructions, deliverables and in-memory adapters."""
    if not isinstance(row, dict) or not isinstance(row.get('session_id'), str) or not SESSION_RE.fullmatch(row['session_id']):
        raise ValueError('invalid observed session identity')
    provider = row.get('provider') if row.get('provider') in {'trae', 'claude', 'antigravity'} else 'codex'
    result = {'session_id': row['session_id'], 'provider': provider,
              'observed_by_board': True}
    for key, limit in TEXT_FIELDS.items():
        value = row.get(key)
        if key == 'model':
            value = clean_model_name(value)
            if value is not None:
                result[key] = value[:limit]
        elif isinstance(value, str):
            result[key] = value[:limit]
    for key in NUMBER_FIELDS:
        value = row.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
            result[key] = value
    for key in BOOL_FIELDS:
        if isinstance(row.get(key), bool):
            result[key] = row[key]
    if 'app_unread' not in result and isinstance(row.get('unread'), bool):
        result['app_unread'] = row['unread']
    result.setdefault('native_session_id', row['session_id'])
    result.setdefault('created_at', result.get('updated_at', 0))
    result.setdefault('updated_at', result['created_at'])
    result.setdefault('last_activity_at', result['updated_at'])
    # An unknown or restored running state must never be invented as completed.
    result['status'] = row.get('status') if row.get('status') in {'running', 'completed'} else 'running'
    if restoring and result['status'] == 'running' or row.get('status') not in {'running', 'completed'}:
        result['status_pending'] = True
    origin_info = resolve_session_origin(row)
    result['origin'] = origin_info['origin']
    result['endpoint'] = origin_info['endpoint']
    if origin_info.get('sub_origin'):
        result['sub_origin'] = origin_info['sub_origin']
    return result


def read_json(path, *, restoring=False):
    """Read an observed-sessions JSON file directly (used for custom paths and legacy compatibility)."""
    path = Path(path)
    if not path.exists():
        return {}
    raw = json.loads(path.read_text())
    if not isinstance(raw, dict) or raw.get('version') != 1 or not isinstance(raw.get('sessions'), dict):
        raise ValueError('invalid observed session metadata file')
    result = {}
    for sid, value in raw['sessions'].items():
        item = metadata(value, restoring=restoring)
        if item['session_id'] != sid:
            raise ValueError('observed session metadata identity mismatch')
        result[sid] = item
    return result


def read(path, *, restoring=False, readonly=False):
    path = Path(path)
    if path.name == STANDARD_FILENAME:
        return _db_read_observed(path.parent, restoring=restoring, readonly=readonly)
    return read_json(path, restoring=restoring)


def read_one(path, session_id, *, restoring=False, readonly=True):
    """Read one session without swallowing persistent storage failures."""
    if not isinstance(session_id, str) or not SESSION_RE.fullmatch(session_id):
        return None
    path = Path(path)
    target = path.parent if path.name == STANDARD_FILENAME else path
    return _db_read_one(target, session_id, restoring=restoring, readonly=readonly)


@contextmanager
def locked(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.with_suffix('.lock').open('a+') as lock:
        os.chmod(lock.name, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def upsert(path, rows, *, excluded=(), prefer_newer=True):
    """Merge observed session metadata atomically into SQLite (or custom JSON path)."""
    path = Path(path)
    if path.name == STANDARD_FILENAME:
        return _db_upsert_observed(path.parent, rows, excluded=excluded, prefer_newer=prefer_newer)
    incoming = {row['session_id']: metadata(row) for row in rows}
    excluded = set(excluded)
    with locked(path):
        previous = read_json(path)
        merged = dict(previous)
        for sid, item in incoming.items():
            current = merged.get(sid)
            if current is None or not prefer_newer or item['updated_at'] >= current['updated_at']:
                merged[sid] = item
        for sid in excluded:
            merged.pop(sid, None)
        added = sum(sid not in previous for sid in merged)
        updated = sum(sid in previous and previous[sid] != value for sid, value in merged.items())
        if merged != previous or not path.exists():
            temporary = path.with_name('.' + path.name + '.' + secrets.token_hex(8))
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(descriptor, 'w') as output:
                    json.dump({'version': 1, 'sessions': merged}, output, ensure_ascii=False, sort_keys=True, allow_nan=False)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        return {'added': added, 'updated': updated, 'total': len(merged)}
