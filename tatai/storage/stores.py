"""Domain storage repositories backed by `<DATA_DIR>/board-state.sqlite3`."""
from collections import OrderedDict
from copy import deepcopy
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
import re
import uuid
import json
import math
import os
import sqlite3
from pathlib import Path
import threading
import time

from tatai.storage.conn_pool import disable_checkpoint_on_close, is_sqlite_io_error
from tatai.storage.db import (
    _OutdatedSchemaVersionError,
    _dir_lock,
    db_exists,
    db_path,
    open_db,
    read_regular_bytes,
    resolve_data_dir,
    write_transaction,
)
from tatai.storage.migrate import (
    SESSION_RE,
    ensure_migrated,
    has_pending_legacy_files,
    sanitize_observed_metadata,
    upsert_observed_row_in_tx,
)

from tatai.storage.wal_keeper import db_and_wal_signature, file_signature


def _is_finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _json_dumps(value, *, sort_keys=False):
    return json.dumps(value, ensure_ascii=False, sort_keys=sort_keys, allow_nan=False)


def _prepare_read(data_dir, *, extra_sources=None):
    """Ensure pending legacy JSON files are migrated; return True if the SQLite DB exists."""
    base = resolve_data_dir(data_dir)
    include_caches = not db_exists(base)
    if has_pending_legacy_files(base, extra_sources=extra_sources, include_external_caches=include_caches):
        ensure_migrated(base, extra_sources=extra_sources)
    return db_exists(base)


# ------------------------------------------------------------------ observed_sessions


def _read_observed_json_readonly(path, *, restoring=False):
    loaded = read_regular_bytes(path)
    if loaded is None:
        return {}
    raw_bytes, _ = loaded
    raw = json.loads(raw_bytes.decode('utf-8'))
    if not isinstance(raw, dict) or raw.get('version') != 1 or not isinstance(raw.get('sessions'), dict):
        raise ValueError('invalid observed session metadata file')
    result = {}
    for sid, value in raw['sessions'].items():
        item = sanitize_observed_metadata(value, restoring=restoring)
        if item['session_id'] != sid:
            raise ValueError('observed session metadata identity mismatch')
        result[sid] = item
    return result


def _read_session_json(path, session_id, *, observed=False, restoring=False):
    """Read only the requested entry; unrelated legacy rows need not be valid."""
    loaded = read_regular_bytes(path)
    if loaded is None:
        return None
    raw = json.loads(loaded[0].decode('utf-8'))
    if not isinstance(raw, dict):
        raise ValueError('invalid session metadata file')
    if observed:
        if raw.get('version') != 1 or not isinstance(raw.get('sessions'), dict):
            raise ValueError('invalid observed session metadata file')
        rows = raw['sessions']
    else:
        rows = raw
    if session_id not in rows:
        return None
    item = rows[session_id]
    if observed:
        item = sanitize_observed_metadata(item, restoring=restoring)
        if item['session_id'] != session_id:
            raise ValueError('observed session metadata identity mismatch')
    elif not isinstance(item, dict):
        raise ValueError('invalid created thread metadata')
    return item


def read_observed_session(data_dir, session_id, *, restoring=False, extra_sources=None, readonly=True):
    """Point-read one persisted session without migrating or scanning SQLite in readonly mode."""
    if not isinstance(session_id, str) or not SESSION_RE.fullmatch(session_id):
        return None
    target = resolve_data_dir(data_dir)
    if target.suffix == '.json' and target.name != 'observed-sessions.json':
        return _read_session_json(target, session_id, observed=True, restoring=restoring)
    base = resolve_data_dir(target.parent if target.name == 'observed-sessions.json' else target)
    exists = db_exists(base) if readonly else _prepare_read(base, extra_sources=extra_sources)
    if exists:
        with open_db(base, readonly=True) as conn:
            row = conn.execute(
                'SELECT session_id, metadata_json FROM observed_sessions WHERE session_id = ?',
                (session_id,),
            ).fetchone()
        if row is None:
            return None
        item = sanitize_observed_metadata(json.loads(row['metadata_json']), restoring=restoring)
        if item['session_id'] != session_id:
            raise ValueError('observed session metadata identity mismatch')
        return item
    return _read_session_json(base / 'observed-sessions.json', session_id, observed=True, restoring=restoring)


def load_created_thread(data_dir, session_id, *, extra_sources=None, readonly=True):
    """Point-read a created thread, with explicit custom JSON fallback on SQLite misses."""
    if not isinstance(session_id, str) or not SESSION_RE.fullmatch(session_id):
        return None
    target = resolve_data_dir(data_dir)
    if target.suffix == '.json' and target.name != 'created-threads.json':
        return _read_session_json(target, session_id)
    base = resolve_data_dir(target.parent if target.name == 'created-threads.json' else target)
    exists = db_exists(base) if readonly else _prepare_read(base, extra_sources=extra_sources)
    if exists:
        with open_db(base, readonly=True) as conn:
            row = conn.execute(
                'SELECT session_id, payload_json FROM created_threads WHERE session_id = ?',
                (session_id,),
            ).fetchone()
        if row is not None:
            item = json.loads(row['payload_json'])
            if not isinstance(item, dict):
                raise ValueError('invalid created thread metadata')
            return item
    custom = (extra_sources or {}).get('created_threads')
    if custom is not None:
        item = _read_session_json(custom, session_id)
        if item is not None:
            return item
    if not exists:
        return _read_session_json(base / 'created-threads.json', session_id)
    return None


def read_observed_sessions(data_dir=None, *, restoring=False, extra_sources=None, readonly=False):
    """Read all observed session metadata rows from `board-state.sqlite3`."""
    base = resolve_data_dir(data_dir)
    if readonly:
        if db_exists(base):
            with open_db(base, readonly=True) as conn:
                rows = conn.execute('SELECT session_id, metadata_json FROM observed_sessions').fetchall()
            result = {}
            for row in rows:
                item = sanitize_observed_metadata(json.loads(row['metadata_json']), restoring=restoring)
                result[item['session_id']] = item
            return result
        legacy = base / 'observed-sessions.json'
        if legacy.exists():
            return _read_observed_json_readonly(legacy, restoring=restoring)
        return {}

    if not _prepare_read(base, extra_sources=extra_sources):
        return {}
    with open_db(base, readonly=True) as conn:
        rows = conn.execute('SELECT session_id, metadata_json FROM observed_sessions').fetchall()
    result = {}
    for row in rows:
        item = sanitize_observed_metadata(json.loads(row['metadata_json']), restoring=restoring)
        result[item['session_id']] = item
    return result


def upsert_observed_sessions(data_dir, rows, *, excluded=(), prefer_newer=True, extra_sources=None):
    """Atomically merge sanitized observed sessions into `board-state.sqlite3`.

    Validates all incoming rows before touching disk and performs zero SQLite writes
    when the merged state is identical to the existing rows.
    """
    incoming = {row['session_id']: sanitize_observed_metadata(row) for row in rows}
    excluded_set = set(excluded)
    base = resolve_data_dir(data_dir)

    with _dir_lock(base):
        ensure_migrated(base, extra_sources=extra_sources)

        if db_exists(base):
            # Fast read-only diff check so an idempotent call never touches DB/WAL mtime.
            with open_db(base, readonly=True) as conn:
                prev_rows = conn.execute('SELECT session_id, metadata_json FROM observed_sessions').fetchall()
                previous = {r['session_id']: json.loads(r['metadata_json']) for r in prev_rows}
            merged = dict(previous)
            for sid, item in incoming.items():
                current = merged.get(sid)
                if current is None or not prefer_newer or item['updated_at'] >= current['updated_at']:
                    merged[sid] = item
            for sid in excluded_set:
                merged.pop(sid, None)
            if merged == previous:
                return {'added': 0, 'updated': 0, 'total': len(previous)}

        with open_db(base, readonly=False) as conn:
            with write_transaction(conn, domain='observed'):
                prev_rows = conn.execute('SELECT session_id, metadata_json FROM observed_sessions').fetchall()
                previous = {r['session_id']: json.loads(r['metadata_json']) for r in prev_rows}
                merged = dict(previous)
                to_upsert = []
                to_delete = []
                for sid, item in incoming.items():
                    current = merged.get(sid)
                    if current is None or not prefer_newer or item['updated_at'] >= current['updated_at']:
                        merged[sid] = item
                for sid in excluded_set:
                    if sid in merged:
                        merged.pop(sid, None)
                    if sid in previous:
                        to_delete.append(sid)
                for sid, value in merged.items():
                    if sid not in previous or previous[sid] != value:
                        to_upsert.append(value)
                added = sum(sid not in previous for sid in merged)
                updated = sum(sid in previous and previous[sid] != value for sid, value in merged.items())
                for sid in to_delete:
                    conn.execute('DELETE FROM observed_sessions WHERE session_id=?', (sid,))
                for item in to_upsert:
                    upsert_observed_row_in_tx(conn, item)
                return {'added': added, 'updated': updated, 'total': len(merged)}


def upsert_observed_sessions_delta(data_dir, rows, *, deleted=(), prefer_newer=True, extra_sources=None):
    """Incrementally merge only changed/deleted observed sessions without scanning the entire table.

    Validates all incoming rows before touching disk and performs zero SQLite writes
    when every target row already matches the database state.
    """
    incoming = {row['session_id']: sanitize_observed_metadata(row) for row in (rows or ())}
    deleted_set = {sid for sid in (deleted or ()) if isinstance(sid, str) and sid and sid not in incoming}
    if not incoming and not deleted_set:
        return {'added': 0, 'updated': 0, 'deleted': 0}
    target_ids = sorted(set(incoming) | deleted_set)
    base = resolve_data_dir(data_dir)

    def _fetch_targets(conn):
        found = {}
        for start in range(0, len(target_ids), 500):
            chunk = target_ids[start:start + 500]
            placeholders = ','.join('?' for _ in chunk)
            for row in conn.execute(
                f'SELECT session_id, metadata_json FROM observed_sessions WHERE session_id IN ({placeholders})',
                chunk,
            ).fetchall():
                found[row['session_id']] = json.loads(row['metadata_json'])
        return found

    with _dir_lock(base):
        ensure_migrated(base, extra_sources=extra_sources)

        if db_exists(base):
            # Fast read-only targeted diff check so an idempotent call never touches DB/WAL mtime.
            with open_db(base, readonly=True) as conn:
                previous = _fetch_targets(conn)
            to_upsert = []
            for sid, item in incoming.items():
                current = previous.get(sid)
                if current is None or (current != item and (not prefer_newer or item['updated_at'] >= current['updated_at'])):
                    to_upsert.append(item)
            to_delete = [sid for sid in deleted_set if sid in previous]
            if not to_upsert and not to_delete:
                return {'added': 0, 'updated': 0, 'deleted': 0}

        with open_db(base, readonly=False) as conn:
            with write_transaction(conn, domain='observed'):
                previous = _fetch_targets(conn)
                to_upsert = []
                added = 0
                updated = 0
                for sid, item in incoming.items():
                    current = previous.get(sid)
                    if current is None:
                        to_upsert.append(item)
                        added += 1
                    elif current != item and (not prefer_newer or item['updated_at'] >= current['updated_at']):
                        to_upsert.append(item)
                        updated += 1
                to_delete = [sid for sid in deleted_set if sid in previous]
                for sid in to_delete:
                    conn.execute('DELETE FROM observed_sessions WHERE session_id=?', (sid,))
                for item in to_upsert:
                    upsert_observed_row_in_tx(conn, item)
                return {'added': added, 'updated': updated, 'deleted': len(to_delete)}


# ------------------------------------------------------------------ created_threads


def load_created_threads(data_dir=None, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    if not _prepare_read(base, extra_sources=extra_sources):
        return {}
    with open_db(base, readonly=True) as conn:
        rows = conn.execute('SELECT session_id, payload_json FROM created_threads').fetchall()
    result = {}
    for row in rows:
        sid = row['session_id']
        if not SESSION_RE.fullmatch(sid):
            continue
        try:
            task = json.loads(row['payload_json'])
        except ValueError:
            continue
        if isinstance(task, dict):
            result[sid] = task
    return result


def save_created_threads(data_dir, threads, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    ensure_migrated(base, extra_sources=extra_sources)
    clean = {
        sid: task
        for sid, task in (threads or {}).items()
        if isinstance(sid, str) and isinstance(task, dict) and SESSION_RE.fullmatch(sid)
    }
    with open_db(base, readonly=False) as conn:
        with write_transaction(conn):
            existing_ids = {r[0] for r in conn.execute('SELECT session_id FROM created_threads').fetchall()}
            for stale_id in existing_ids - set(clean):
                conn.execute('DELETE FROM created_threads WHERE session_id=?', (stale_id,))
            for sid, task in clean.items():
                provider = task.get('provider') if isinstance(task.get('provider'), str) else 'codex'
                title = task.get('title') if isinstance(task.get('title'), str) else None
                cwd = task.get('cwd') if isinstance(task.get('cwd'), str) else None
                updated_at = float(task['updated_at']) if _is_finite_number(task.get('updated_at')) else 0.0
                conn.execute(
                    '''
                    INSERT INTO created_threads(session_id, provider, title, cwd, updated_at, payload_json)
                    VALUES(?,?,?,?,?,?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        provider=excluded.provider, title=excluded.title, cwd=excluded.cwd,
                        updated_at=excluded.updated_at, payload_json=excluded.payload_json
                    ''',
                    (sid, provider, title, cwd, updated_at, _json_dumps(task)),
                )


# ------------------------------------------------------------------ read_markers


def load_read_markers(data_dir=None, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    if not _prepare_read(base, extra_sources=extra_sources):
        return {}
    with open_db(base, readonly=True) as conn:
        rows = conn.execute('SELECT session_id, seen_at FROM read_markers').fetchall()
    return {row['session_id']: row['seen_at'] for row in rows}


def save_read_marker(data_dir, session_id, seen_at, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    ensure_migrated(base, extra_sources=extra_sources)
    now = time.time()
    val = float(seen_at)
    with open_db(base, readonly=False) as conn:
        with write_transaction(conn):
            conn.execute(
                '''
                INSERT INTO read_markers(session_id, seen_at, updated_at) VALUES(?,?,?)
                ON CONFLICT(session_id) DO UPDATE SET
                    seen_at=MAX(read_markers.seen_at, excluded.seen_at),
                    updated_at=excluded.updated_at
                ''',
                (session_id, val, now),
            )
            row = conn.execute('SELECT seen_at FROM read_markers WHERE session_id=?', (session_id,)).fetchone()
            return row['seen_at'] if row else val


# ------------------------------------------------------------------ archived_sessions


def load_archived_sessions(data_dir=None, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    if not _prepare_read(base, extra_sources=extra_sources):
        return {}
    with open_db(base, readonly=True) as conn:
        rows = conn.execute('SELECT session_id, archived_at FROM archived_sessions').fetchall()
    return {row['session_id']: row['archived_at'] for row in rows}


def set_archived_session(data_dir, session_id, archived_at, *, extra_sources=None):
    """Persist archive timestamp for `session_id`, or delete the row when `archived_at` is None."""
    base = resolve_data_dir(data_dir)
    ensure_migrated(base, extra_sources=extra_sources)
    now = time.time()
    with open_db(base, readonly=False) as conn:
        with write_transaction(conn):
            if archived_at is None:
                conn.execute('DELETE FROM archived_sessions WHERE session_id=?', (session_id,))
            else:
                conn.execute(
                    '''
                    INSERT INTO archived_sessions(session_id, archived_at, updated_at) VALUES(?,?,?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        archived_at=excluded.archived_at, updated_at=excluded.updated_at
                    ''',
                    (session_id, float(archived_at), now),
                )


# ------------------------------------------------------------------ followup_requests


def load_followup_requests(data_dir=None, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    if not _prepare_read(base, extra_sources=extra_sources):
        return {}
    with open_db(base, readonly=True) as conn:
        rows = conn.execute('SELECT request_key, accepted_at FROM followup_requests').fetchall()
    return {row['request_key']: row['accepted_at'] for row in rows}


def record_followup_request(
    data_dir, session_id, request_id, accepted_at=None, *, max_entries=2000, keep_entries=1000, extra_sources=None
):
    base = resolve_data_dir(data_dir)
    ensure_migrated(base, extra_sources=extra_sources)
    now = float(time.time() if accepted_at is None else accepted_at)
    req_key = f'{session_id}:{request_id}'
    with open_db(base, readonly=False) as conn:
        with write_transaction(conn):
            conn.execute(
                '''
                INSERT INTO followup_requests(request_key, session_id, request_id, accepted_at)
                VALUES(?,?,?,?)
                ON CONFLICT(request_key) DO UPDATE SET accepted_at=excluded.accepted_at
                ''',
                (req_key, session_id, request_id, now),
            )
            total = int(conn.execute('SELECT COUNT(*) FROM followup_requests').fetchone()[0])
            if total > max_entries:
                conn.execute(
                    '''
                    DELETE FROM followup_requests WHERE request_key NOT IN (
                        SELECT request_key FROM followup_requests
                        ORDER BY accepted_at DESC LIMIT ?
                    )
                    ''',
                    (keep_entries,),
                )
    return now


# ------------------------------------------------------------------ runtime_kv

VIEWED_MARKER_KV_PREFIX = 'viewed_marker:'


def load_viewed_markers(data_dir=None, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    if not _prepare_read(base, extra_sources=extra_sources):
        return {}
    with open_db(base, readonly=True) as conn:
        rows = conn.execute('SELECT key, value_json FROM runtime_kv WHERE key GLOB ?',
                            (VIEWED_MARKER_KV_PREFIX + '*',)).fetchall()
    markers = {}
    for row in rows:
        sid = row['key'][len(VIEWED_MARKER_KV_PREFIX):]
        try:
            value = json.loads(row['value_json'])
        except ValueError:
            continue
        if sid and _is_finite_number(value) and value > 0:
            markers[sid] = float(value)
    return markers


def save_viewed_marker(data_dir, session_id, viewed_at, *, extra_sources=None):
    value = float(viewed_at)
    if not math.isfinite(value) or value < 0:
        raise ValueError('invalid viewed timestamp')
    base = resolve_data_dir(data_dir)
    ensure_migrated(base, extra_sources=extra_sources)
    key = VIEWED_MARKER_KV_PREFIX + session_id
    with open_db(base, readonly=False) as conn, write_transaction(conn):
        previous = _read_kv(conn, key, 0)
        if _is_finite_number(previous) and previous >= value:
            return float(previous)
        _upsert_kv(conn, key, value)
    return value


def get_kv(data_dir, key, default=None, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    if not _prepare_read(base, extra_sources=extra_sources):
        return default
    with open_db(base, readonly=True) as conn:
        return _read_kv(conn, key, default)


def _read_kv(conn, key, default=None):
    row = conn.execute('SELECT value_json FROM runtime_kv WHERE key=?', (key,)).fetchone()
    if row is None:
        return default
    try:
        return json.loads(row['value_json'])
    except ValueError:
        return default


def set_kv(data_dir, key, value, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    ensure_migrated(base, extra_sources=extra_sources)
    with open_db(base, readonly=False) as conn, write_transaction(conn):
        _upsert_kv(conn, key, value)


def _upsert_kv(conn, key, value):
    conn.execute(
        '''
        INSERT INTO runtime_kv(key, value_json, updated_at) VALUES(?,?,?)
        ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
        ''',
        (key, _json_dumps(value), time.time()),
    )


def delete_kv(data_dir, key):
    base = resolve_data_dir(data_dir)
    if not db_exists(base):
        return False
    with open_db(base, readonly=False) as conn:
        with write_transaction(conn):
            cur = conn.execute('DELETE FROM runtime_kv WHERE key=?', (key,))
            return cur.rowcount > 0


# ------------------------------------------------------------------ session_prefs


def _decode_pref_row(row):
    extra = {}
    if row['extra_json']:
        try:
            parsed = json.loads(row['extra_json'])
            if isinstance(parsed, dict):
                extra = parsed
        except ValueError:
            pass
    result = dict(extra)
    result['standby_minutes'] = int(row['standby_minutes'])
    result['away'] = bool(row['away'])
    result['remote_allow'] = bool(row['remote_allow'])
    return result


def get_session_prefs(data_dir, provider, session_id, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    if not _prepare_read(base, extra_sources=extra_sources):
        return {}
    with open_db(base, readonly=True) as conn:
        row = conn.execute(
            'SELECT standby_minutes, away, remote_allow, extra_json FROM session_prefs WHERE provider=? AND session_id=?',
            (provider, session_id),
        ).fetchone()
    return _decode_pref_row(row) if row is not None else {}


_SESSION_PREFS_CACHE = OrderedDict()
_SESSION_PREFS_LOCK = threading.Lock()


def _session_prefs_signature(base):
    # A directory entry change can introduce legacy files before the database changes.
    return db_and_wal_signature(db_path(base)), file_signature(base)


def get_all_session_prefs(data_dir, provider, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    key = (str(base), provider)
    signature = None
    if not extra_sources:
        with _SESSION_PREFS_LOCK:
            signature = _session_prefs_signature(base)
            cached = _SESSION_PREFS_CACHE.get(key)
            if cached is not None and cached[0] == signature:
                _SESSION_PREFS_CACHE.move_to_end(key)
                return deepcopy(cached[1])

    if not _prepare_read(base, extra_sources=extra_sources):
        return {}
    with open_db(base, readonly=True) as conn:
        rows = conn.execute(
            'SELECT session_id, standby_minutes, away, remote_allow, extra_json FROM session_prefs WHERE provider=?',
            (provider,),
        ).fetchall()
    decoded = {row['session_id']: _decode_pref_row(row) for row in rows}
    if signature is not None:
        with _SESSION_PREFS_LOCK:
            if signature == _session_prefs_signature(base):
                _SESSION_PREFS_CACHE[key] = (signature, decoded)
                _SESSION_PREFS_CACHE.move_to_end(key)
                if len(_SESSION_PREFS_CACHE) > 64:
                    _SESSION_PREFS_CACHE.popitem(last=False)
                return deepcopy(decoded)
    return decoded


def update_session_prefs(data_dir, provider, session_id, updater, *, extra_sources=None):
    """Atomically read-modify-write one session's preferences in `session_prefs`."""
    base = resolve_data_dir(data_dir)
    ensure_migrated(base, extra_sources=extra_sources)
    now = time.time()
    with open_db(base, readonly=False) as conn:
        with write_transaction(conn):
            row = conn.execute(
                'SELECT standby_minutes, away, remote_allow, extra_json FROM session_prefs WHERE provider=? AND session_id=?',
                (provider, session_id),
            ).fetchone()
            current = _decode_pref_row(row) if row is not None else {}
            updated = updater(current)
            standby = int(updated.get('standby_minutes', 0))
            away = 1 if updated.get('away') is True else 0
            remote_allow = 1 if updated.get('remote_allow') is True else 0
            extra = {k: v for k, v in updated.items() if k not in {'standby_minutes', 'away', 'remote_allow'}}
            conn.execute(
                '''
                INSERT INTO session_prefs(provider, session_id, standby_minutes, away, remote_allow, extra_json, updated_at)
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(provider, session_id) DO UPDATE SET
                    standby_minutes=excluded.standby_minutes,
                    away=excluded.away,
                    remote_allow=excluded.remote_allow,
                    extra_json=excluded.extra_json,
                    updated_at=excluded.updated_at
                ''',
                (provider, session_id, standby, away, remote_allow, _json_dumps(extra), now),
            )
    with _SESSION_PREFS_LOCK:
        _SESSION_PREFS_CACHE.pop((str(base), provider), None)
    return dict(updated)


# ------------------------------------------------------------------ usage_snapshots


def _valid_usage_doc(raw):
    if not isinstance(raw, dict):
        return None
    sampled_at = raw.get('sampledAt')
    windows = raw.get('windows')
    if not _is_finite_number(sampled_at) or not isinstance(windows, list) or not windows:
        return None
    return raw


def get_usage_snapshot(data_dir, provider, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    if not _prepare_read(base, extra_sources=extra_sources):
        return None
    with open_db(base, readonly=True) as conn:
        row = conn.execute(
            'SELECT payload_json FROM usage_snapshots WHERE provider=?', (provider,)
        ).fetchone()
    if row is None:
        return None
    try:
        return _valid_usage_doc(json.loads(row['payload_json']))
    except ValueError:
        return None


def save_usage_snapshot(data_dir, provider, snapshot, *, extra_sources=None, auto_migrate=True):
    doc = _valid_usage_doc(snapshot)
    if doc is None:
        return False
    base = resolve_data_dir(data_dir)
    if auto_migrate:
        ensure_migrated(base, extra_sources=extra_sources)
    sampled_val = float(doc['sampledAt'])
    plan_tier = doc.get('planTier') if isinstance(doc.get('planTier'), str) and doc.get('planTier').strip() else None
    now = time.time()
    with open_db(base, readonly=False) as conn:
        with write_transaction(conn):
            existing = conn.execute(
                'SELECT sampled_at FROM usage_snapshots WHERE provider=?', (provider,)
            ).fetchone()
            if existing is not None and float(existing['sampled_at']) > sampled_val:
                return False
            conn.execute(
                '''
                INSERT INTO usage_snapshots(provider, sampled_at, plan_tier, payload_json, updated_at)
                VALUES(?,?,?,?,?)
                ON CONFLICT(provider) DO UPDATE SET
                    sampled_at=excluded.sampled_at,
                    plan_tier=excluded.plan_tier,
                    payload_json=excluded.payload_json,
                    updated_at=excluded.updated_at
                ''',
                (provider, sampled_val, plan_tier, _json_dumps(doc), now),
            )
    return True


def sync_usage_from_json(data_dir, provider, json_path=None):
    """Ingest a newer external statusline JSON cache into `usage_snapshots` without deleting the JSON.

    Returns the freshest valid snapshot across SQLite and `json_path`, or None.
    """
    base = resolve_data_dir(data_dir)
    file_snap = None
    if json_path is not None:
        try:
            loaded = read_regular_bytes(Path(json_path))
            if loaded is not None:
                file_snap = _valid_usage_doc(json.loads(loaded[0].decode('utf-8')))
        except Exception:
            file_snap = None

    db_snap = None
    if db_exists(base):
        with open_db(base, readonly=True) as conn:
            row = conn.execute('SELECT payload_json FROM usage_snapshots WHERE provider=?', (provider,)).fetchone()
            if row is not None:
                try:
                    db_snap = _valid_usage_doc(json.loads(row['payload_json']))
                except ValueError:
                    db_snap = None

    if file_snap is not None:
        if db_snap is None or float(file_snap['sampledAt']) > float(db_snap['sampledAt']):
            try:
                save_usage_snapshot(base, provider, file_snap, auto_migrate=False)
            except Exception:
                pass
            return file_snap
        return db_snap
    return db_snap


# ------------------------------------------------------------------ confirmation_settings & confirmation_pending


def read_confirmation_enabled(data_dir, session_id, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    if not _prepare_read(base, extra_sources=extra_sources):
        return False
    with open_db(base, readonly=True) as conn:
        row = conn.execute(
            'SELECT enabled FROM confirmation_settings WHERE session_id=?', (session_id,)
        ).fetchone()
    return bool(row and row['enabled'])


def read_confirmation_pending(data_dir, session_id, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    if not _prepare_read(base, extra_sources=extra_sources):
        return None
    with open_db(base, readonly=True) as conn:
        row = conn.execute(
            'SELECT payload_json FROM confirmation_pending WHERE session_id=?', (session_id,)
        ).fetchone()
    if row is None:
        return None
    try:
        state = json.loads(row['payload_json'])
    except ValueError:
        return None
    return state.copy() if isinstance(state, dict) and state.get('source') == 'board' else None


def confirmation_transaction(data_dir, callback, *, extra_sources=None):
    """Run ``callback(settings_dict, pending_dict)`` inside one SQLite ``BEGIN IMMEDIATE`` transaction."""
    base = resolve_data_dir(data_dir)
    ensure_migrated(base, extra_sources=extra_sources)
    now = time.time()
    with open_db(base, readonly=False) as conn:
        with write_transaction(conn):
            settings = {
                row['session_id']: True
                for row in conn.execute('SELECT session_id FROM confirmation_settings WHERE enabled=1').fetchall()
            }
            pending = {}
            for row in conn.execute('SELECT session_id, payload_json FROM confirmation_pending').fetchall():
                try:
                    val = json.loads(row['payload_json'])
                    if isinstance(val, dict):
                        pending[row['session_id']] = val
                except ValueError:
                    continue

            result, settings_changed, pending_changed = callback(settings, pending)

            if settings_changed:
                existing_s = {r[0] for r in conn.execute('SELECT session_id FROM confirmation_settings').fetchall()}
                active_s = {sid for sid, val in settings.items() if val is True}
                for stale in existing_s - active_s:
                    conn.execute('DELETE FROM confirmation_settings WHERE session_id=?', (stale,))
                for sid in active_s:
                    conn.execute(
                        '''
                        INSERT INTO confirmation_settings(session_id, enabled, updated_at) VALUES(?,1,?)
                        ON CONFLICT(session_id) DO UPDATE SET enabled=1, updated_at=excluded.updated_at
                        ''',
                        (sid, now),
                    )

            if pending_changed:
                existing_p = {r[0] for r in conn.execute('SELECT session_id FROM confirmation_pending').fetchall()}
                active_p = {sid: state for sid, state in pending.items() if isinstance(state, dict)}
                for stale in existing_p - set(active_p):
                    conn.execute('DELETE FROM confirmation_pending WHERE session_id=?', (stale,))
                for sid, state in active_p.items():
                    source = str(state.get('source') or '')
                    phase = str(state.get('phase') or '')
                    prompt = state.get('prompt') if isinstance(state.get('prompt'), str) else None
                    turn_id = state.get('turn_id') if isinstance(state.get('turn_id'), str) else None
                    summary = state.get('summary') if isinstance(state.get('summary'), str) else None
                    conn.execute(
                        '''
                        INSERT INTO confirmation_pending(session_id, source, phase, prompt, turn_id, summary, payload_json, updated_at)
                        VALUES(?,?,?,?,?,?,?,?)
                        ON CONFLICT(session_id) DO UPDATE SET
                            source=excluded.source, phase=excluded.phase, prompt=excluded.prompt,
                            turn_id=excluded.turn_id, summary=excluded.summary,
                            payload_json=excluded.payload_json, updated_at=excluded.updated_at
                        ''',
                        (sid, source, phase, prompt, turn_id, summary, _json_dumps(state), now),
                    )
            return result


# ------------------------------------------------------------------ feishu_state


def load_feishu_state(data_dir=None, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    if not _prepare_read(base, extra_sources=extra_sources):
        return {}
    with open_db(base, readonly=True) as conn:
        rows = conn.execute('SELECT state_key, value_json FROM feishu_state').fetchall()
    state = {}
    for row in rows:
        try:
            state[row['state_key']] = json.loads(row['value_json'])
        except ValueError:
            continue
    return state


def save_feishu_state(data_dir, state, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    ensure_migrated(base, extra_sources=extra_sources)
    clean = state if isinstance(state, dict) else {}
    now = time.time()
    with open_db(base, readonly=False) as conn:
        with write_transaction(conn):
            existing = {r[0] for r in conn.execute('SELECT state_key FROM feishu_state').fetchall()}
            for stale in existing - set(clean):
                conn.execute('DELETE FROM feishu_state WHERE state_key=?', (stale,))
            for key, value in clean.items():
                if not isinstance(key, str):
                    continue
                conn.execute(
                    '''
                    INSERT INTO feishu_state(state_key, value_json, updated_at) VALUES(?,?,?)
                    ON CONFLICT(state_key) DO UPDATE SET
                        value_json=excluded.value_json, updated_at=excluded.updated_at
                    ''',
                    (key, _json_dumps(value), now),
                )


class WorktreeStore:
    """Session worktrees, launch reservations, and repository integration state."""

    _revision_lock = threading.Lock()
    _revisions = {}

    _SETTINGS_KEY = 'worktree_settings'
    _SETTINGS_DEFAULTS = {
        'auto_merge_on_complete': True, 'auto_commit_main_after_deploy': True, 'enforce_isolated_writes': True,
        'sync_remote_before_deploy': True, 'auto_deploy_after_merge': True,
    }
    _WORKTREE_FIELDS = frozenset({
        'repo_root', 'worktree_path', 'branch_name', 'base_ref', 'base_commit',
        'host', 'channel', 'managed_by_tower', 'status', 'size_bytes', 'file_count',
        'meta', 'cleaned_at',
    })
    _WAITER_FIELDS = frozenset({
        'payload', 'waiting_for', 'status', 'dirty_warning', 'error_message', 'started_at',
    })
    _INTEGRATION_JOB_FIELDS = frozenset({
        'state', 'blocker', 'message', 'head_commit', 'merged_commit', 'deploy_requested',
        'deploy_summary', 'conflict_attempts', 'meta', 'blocked_at', 'completed_at',
    })
    _INTEGRATOR_FIELDS = frozenset({
        'session_id', 'host', 'title', 'active_run_session_id', 'active_batch_id',
        'status', 'last_deployed_commit', 'meta',
    })

    def __init__(self, data_dir=None):
        self.data_dir = resolve_data_dir(data_dir)

    def write_revision(self):
        """Return the in-process revision shared by Worktree stores for this data directory."""
        with self._revision_lock:
            return self._revisions.get(self.data_dir, 0)

    def _settings_with_defaults(self, saved):
        saved = saved if isinstance(saved, dict) else {}
        settings = self._SETTINGS_DEFAULTS.copy()
        settings.update({key: saved[key] for key in settings if isinstance(saved.get(key), bool)})
        return settings

    def get_settings(self) -> dict:
        return self._settings_with_defaults(get_kv(self.data_dir, self._SETTINGS_KEY))

    def set_settings(self, updates: dict) -> dict:
        if (not isinstance(updates, dict) or not updates or updates.keys() - self._SETTINGS_DEFAULTS.keys()
                or any(not isinstance(value, bool) for value in updates.values())):
            raise ValueError('请提供有效的 Worktree 设置键及对应布尔值')
        with self._write() as conn:
            settings = self._settings_with_defaults(_read_kv(conn, self._SETTINGS_KEY))
            settings.update(updates)
            _upsert_kv(conn, self._SETTINGS_KEY, settings)
        return settings

    @staticmethod
    def _decode(row):
        if row is None:
            return None
        result = dict(row)
        for field in ('meta', 'payload', 'waiting_for'):
            column = field + '_json'
            if column in result:
                result[field] = json.loads(result.pop(column))
        for field in ('managed_by_tower', 'deploy_requested'):
            if field in result:
                result[field] = bool(result[field])
        return result

    @staticmethod
    def _encode(values, allowed):
        unsupported = values.keys() - allowed
        if unsupported:
            raise ValueError(f'Invalid worktree store fields: {sorted(unsupported)}')
        return {
            key + '_json' if key in ('meta', 'payload', 'waiting_for') else key:
            _json_dumps(value) if key in ('meta', 'payload', 'waiting_for') else value
            for key, value in values.items()
        }

    @contextmanager
    def _reader(self):
        if not db_exists(self.data_dir):
            yield None
            return
        with ExitStack() as stack:
            try:
                conn = stack.enter_context(open_db(self.data_dir, readonly=True, require_current_schema=True))
            except _OutdatedSchemaVersionError:
                # The first Worktree query may need to upgrade an older database.
                with open_db(self.data_dir):
                    pass
                conn = stack.enter_context(open_db(self.data_dir, readonly=True, require_current_schema=True))
            yield conn

    def _read(self, sql, params=()):
        for attempt in range(2):
            try:
                with self._reader() as conn:
                    return [] if conn is None else [self._decode(row) for row in conn.execute(sql, params)]
            except sqlite3.OperationalError as exc:
                if attempt == 0 and is_sqlite_io_error(exc):
                    continue
                raise

    def _recovery_read(self, sql, params=()):
        """Recovery hints must never migrate or create the source database."""
        path = db_path(self.data_dir).expanduser().resolve()
        if not path.is_file():
            return []
        try:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1.0)) as conn:
                disable_checkpoint_on_close(conn)
                conn.row_factory = sqlite3.Row
                return [dict(row) for row in conn.execute(sql, params)]
        except sqlite3.OperationalError as exc:
            if 'no such table' in str(exc):
                return []
            raise

    def find_latest_integration_job_by_branch(self, repo_root, branch_name):
        rows = self._recovery_read(
            'SELECT * FROM worktree_integration_jobs WHERE repo_root=? AND branch_name=? '
            'ORDER BY created_at DESC, rowid DESC LIMIT 1', (str(repo_root), branch_name))
        return self._decode(rows[0]) if rows else None

    def find_session_hints_for_worktree(self, *, worktree_path=None, session_id=None):
        clauses, params = [], []
        for column, value in (('cwd', worktree_path), ('session_id', session_id)):
            if value is not None:
                clauses.append(column + '=?')
                params.append(str(value))
        if not clauses:
            return []
        result = []
        for table in ('created_threads', 'observed_sessions'):
            for row in self._recovery_read('SELECT * FROM ' + table + ' WHERE ' + ' OR '.join(clauses), params):
                payload = {}
                for key in ('metadata_json', 'payload_json'):
                    try:
                        value = json.loads(row.get(key) or '{}')
                        if isinstance(value, dict):
                            payload.update(value)
                    except (ValueError, TypeError):
                        pass
                result.append({
                    'session_id': row['session_id'],
                    'provider': payload.get('provider') or row.get('provider'),
                    'title': payload.get('title') or row.get('title') or '',
                    'cwd': row.get('cwd') or payload.get('cwd'),
                    'is_team_worker': bool(payload.get('is_team_worker')),
                    'source': table,
                })
        return result

    def read_snapshot(self) -> dict:
        """Read Worktree rows and settings in one SQLite snapshot, excluding expired leases."""
        queries = {
            'worktrees': ('SELECT * FROM session_worktrees ORDER BY created_at, rowid', ()),
            'repo_integrators': ('SELECT * FROM worktree_repo_integrators ORDER BY created_at, rowid', ()),
            'integration_jobs': ('SELECT * FROM worktree_integration_jobs ORDER BY created_at, rowid', ()),
            'repo_leases': ('SELECT * FROM worktree_repo_leases WHERE expires_at>? ORDER BY repo_root', (time.time(),)),
            'waiters': ('SELECT * FROM worktree_wait_queue ORDER BY created_at, rowid', ()),
        }
        for attempt in range(2):
            try:
                with self._reader() as conn:
                    if conn is None:
                        return {**{key: [] for key in queries}, 'settings': self._SETTINGS_DEFAULTS.copy()}
                    conn.execute('BEGIN')
                    try:
                        snapshot = {
                            key: [self._decode(row) for row in conn.execute(sql, params)]
                            for key, (sql, params) in queries.items()
                        }
                        snapshot['settings'] = self._settings_with_defaults(_read_kv(conn, self._SETTINGS_KEY))
                        return snapshot
                    finally:
                        if conn.in_transaction:
                            try:
                                conn.execute('ROLLBACK')
                            except sqlite3.Error:
                                pass
            except sqlite3.OperationalError as exc:
                if attempt == 0 and is_sqlite_io_error(exc):
                    continue
                raise

    @contextmanager
    def _write(self):
        ensure_migrated(self.data_dir)
        with open_db(self.data_dir) as conn:
            with write_transaction(conn, db_path=db_path(self.data_dir), domain='worktree'):
                yield conn
            if conn.total_changes:
                with self._revision_lock:
                    self._revisions[self.data_dir] = self._revisions.get(self.data_dir, 0) + 1

    def _insert(self, table, session_id, values, *, ignore_existing=False):
        now = time.time()
        values = dict(values, session_id=session_id, created_at=now, updated_at=now)
        placeholders = ', '.join('?' for _ in values)
        on_conflict = ' ON CONFLICT(session_id) DO NOTHING' if ignore_existing else ''
        with self._write() as conn:
            cursor = conn.execute(
                f"INSERT INTO {table} ({', '.join(values)}) VALUES ({placeholders}){on_conflict}",
                tuple(values.values()),
            )
            if cursor.rowcount != 1:
                return None
            return self._decode(conn.execute(
                f'SELECT * FROM {table} WHERE session_id=?', (session_id,)
            ).fetchone())

    @staticmethod
    def _update_in_tx(conn, table, record_id, values, expected_status, *,
                      key='session_id', status_field='status'):
        values = dict(values, updated_at=time.time())
        assignments = ', '.join(f'{key}=?' for key in values)
        sql = f'UPDATE {table} SET {assignments} WHERE {key}=?'
        params = (*values.values(), record_id)
        if expected_status is not None:
            sql += f' AND {status_field}=?'
            params += (expected_status,)
        if conn.execute(sql, params).rowcount != 1:
            return None
        return WorktreeStore._decode(conn.execute(
            f'SELECT * FROM {table} WHERE {key}=?', (record_id,)
        ).fetchone())

    def _list(self, table, *, repo_root=None, status=None):
        conditions, params = [], []
        if repo_root is not None:
            conditions.append('repo_root=?')
            params.append(str(repo_root))
        if status is not None:
            statuses = (status,) if isinstance(status, str) else tuple(status)
            if not statuses:
                return []
            conditions.append('status IN (' + ', '.join('?' for _ in statuses) + ')')
            params.extend(statuses)
        where = ' WHERE ' + ' AND '.join(conditions) if conditions else ''
        return self._read(f'SELECT * FROM {table}{where} ORDER BY created_at, rowid', params)

    def create_worktree(self, session_id, **fields):
        """Reserve the session ID before creating anything on disk."""
        return self._insert(
            'session_worktrees', session_id, self._encode(fields, self._WORKTREE_FIELDS),
            ignore_existing=True,
        )

    def get_worktree(self, session_id):
        rows = self._read('SELECT * FROM session_worktrees WHERE session_id=?', (session_id,))
        return rows[0] if rows else None

    def list_worktrees(self, *, repo_root=None, status=None):
        return self._list('session_worktrees', repo_root=repo_root, status=status)

    def update_worktree(self, session_id, *, expected_status=None, **fields):
        with self._write() as conn:
            return self._update_in_tx(
                conn, 'session_worktrees', session_id,
                self._encode(fields, self._WORKTREE_FIELDS), expected_status,
            )

    def update_worktree_meta(self, session_id, updates, *, allowed_statuses=None, **fields):
        """Patch metadata without overwriting settings or merge results from another writer."""
        with self._write() as conn:
            row = self._decode(conn.execute(
                'SELECT * FROM session_worktrees WHERE session_id=?', (session_id,),
            ).fetchone())
            if (not row or not row['managed_by_tower']
                    or allowed_statuses is not None and row['status'] not in allowed_statuses):
                return None
            fields['meta'] = dict(row['meta'], **updates)
            return self._update_in_tx(
                conn, 'session_worktrees', session_id, self._encode(fields, self._WORKTREE_FIELDS), None,
            )

    def delete_worktree(self, session_id):
        with self._write() as conn:
            return conn.execute(
                'DELETE FROM session_worktrees WHERE session_id=?', (session_id,)
            ).rowcount == 1

    def managed_total_bytes(self):
        rows = self._read(
            """SELECT COALESCE(SUM(size_bytes), 0) AS total FROM session_worktrees
               WHERE managed_by_tower=1 AND status NOT IN ('cleaned', 'orphaned')"""
        )
        return rows[0]['total'] if rows else 0

    def get_repo_preference(self, repo_root):
        rows = self._read(
            'SELECT preference FROM worktree_repo_prefs WHERE repo_root=?', (str(repo_root),)
        )
        return rows[0]['preference'] if rows else None

    def set_repo_preference(self, repo_root, preference):
        with self._write() as conn:
            conn.execute(
                """INSERT INTO worktree_repo_prefs (repo_root, preference, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(repo_root) DO UPDATE
                   SET preference=excluded.preference, updated_at=excluded.updated_at""",
                (str(repo_root), preference, time.time()),
            )

    def get_repo_post_deploy_verify(self, repo_root):
        root = str(Path(repo_root).expanduser().resolve())
        rows = self._read(
            'SELECT * FROM worktree_repo_post_deploy_verify WHERE repo_root=?', (root,))
        if not rows:
            return dict(repo_root=root, enabled=False, steps=[], updated_at=0.0)
        row = rows[0]
        return dict(repo_root=root, enabled=bool(row['enabled']),
                    steps=json.loads(row['steps_json']), updated_at=float(row['updated_at']))

    def set_repo_post_deploy_verify(self, repo_root, enabled, steps):
        from tatai.core.orchestration.delegation_runtime import normalize_project_post_deploy_verify
        normalized, error = normalize_project_post_deploy_verify(steps)
        if error:
            raise ValueError(error)
        if not isinstance(enabled, bool):
            raise ValueError('enabled must be a boolean')
        root = str(Path(repo_root).expanduser().resolve())
        with self._write() as conn:
            conn.execute(
                """INSERT INTO worktree_repo_post_deploy_verify
                   (repo_root, enabled, steps_json, updated_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(repo_root) DO UPDATE SET enabled=excluded.enabled,
                   steps_json=excluded.steps_json, updated_at=excluded.updated_at""",
                (root, int(enabled), _json_dumps(normalized), time.time()),
            )

    def delete_repo_preference(self, repo_root):
        with self._write() as conn:
            return conn.execute(
                'DELETE FROM worktree_repo_prefs WHERE repo_root=?', (str(repo_root),)
            ).rowcount == 1

    def enqueue_waiter(self, session_id, *, repo_root, host, title, payload, waiting_for):
        return self._insert('worktree_wait_queue', session_id, {
            'repo_root': str(repo_root), 'host': host, 'title': title,
            'payload_json': _json_dumps(payload), 'waiting_for_json': _json_dumps(waiting_for),
            'status': 'waiting',
        }, ignore_existing=True)

    def get_waiter(self, session_id):
        rows = self._read('SELECT * FROM worktree_wait_queue WHERE session_id=?', (session_id,))
        return rows[0] if rows else None

    def list_waiters(self, *, repo_root=None, status=None):
        return self._list('worktree_wait_queue', repo_root=repo_root, status=status)

    def update_waiter(self, session_id, *, expected_status=None, **fields):
        with self._write() as conn:
            return self._update_in_tx(
                conn, 'worktree_wait_queue', session_id,
                self._encode(fields, self._WAITER_FIELDS), expected_status,
            )

    def delete_waiter(self, session_id):
        with self._write() as conn:
            return conn.execute(
                'DELETE FROM worktree_wait_queue WHERE session_id=?', (session_id,)
            ).rowcount == 1

    def claim_waiter(self, repo_root):
        """Reserve one main checkout and its FIFO head in the same SQLite transaction."""
        with self._write() as conn:
            row = conn.execute(
                """SELECT session_id FROM worktree_wait_queue
                   WHERE repo_root=? AND status='waiting'
                     AND NOT EXISTS (
                       SELECT 1 FROM worktree_wait_queue WHERE repo_root=? AND status='dispatching'
                     )
                   ORDER BY created_at, rowid LIMIT 1""",
                (str(repo_root), str(repo_root)),
            ).fetchone()
            if row is None:
                return None
            return self._update_in_tx(conn, 'worktree_wait_queue', row['session_id'], {
                'status': 'dispatching', 'started_at': time.time(),
            }, 'waiting')

    def fail_interrupted_waiters(self, error_message):
        """Release all reservations left by the previous board process."""
        if not db_exists(self.data_dir):
            return []
        with self._write() as conn:
            recovered = [
                row['session_id'] for row in conn.execute(
                    "SELECT session_id FROM worktree_wait_queue WHERE status='dispatching' ORDER BY created_at, rowid"
                )
            ]
            if recovered:
                conn.execute(
                    """UPDATE worktree_wait_queue SET status='failed', error_message=?, updated_at=?
                       WHERE status='dispatching'""",
                    (error_message, time.time()),
                )
        return recovered

    def create_integration_job(
        self, job_id, *, repo_root, worktree_session_id, bound_session_id, turn_key,
        branch_name, target_branch, state='queued', deploy_requested=False, deploy_summary=None,
        head_commit=None, merged_commit=None, blocker=None, message=None, conflict_attempts=0, meta=None,
        blocked_at=None, completed_at=None,
    ):
        """Create a job once per worktree turn and return the existing row on retry."""
        with self._write() as conn:
            now = time.time()
            conn.execute(
                """INSERT INTO worktree_integration_jobs (
                       job_id, repo_root, worktree_session_id, bound_session_id, turn_key,
                       branch_name, target_branch, state, deploy_requested, deploy_summary,
                       head_commit, merged_commit, blocker, message, conflict_attempts, meta_json,
                       created_at, updated_at, blocked_at, completed_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(worktree_session_id, turn_key) DO NOTHING""",
                (job_id, str(repo_root), worktree_session_id, bound_session_id, turn_key,
                 branch_name, target_branch, state, deploy_requested, deploy_summary,
                 head_commit, merged_commit, blocker, message, conflict_attempts, _json_dumps({} if meta is None else meta),
                 now, now, blocked_at, completed_at),
            )
            return self._decode(conn.execute(
                'SELECT * FROM worktree_integration_jobs WHERE worktree_session_id=? AND turn_key=?',
                (worktree_session_id, turn_key),
            ).fetchone())

    def get_integration_job(self, job_id):
        rows = self._read('SELECT * FROM worktree_integration_jobs WHERE job_id=?', (job_id,))
        return rows[0] if rows else None

    def get_integration_job_by_turn(self, worktree_session_id, turn_key):
        rows = self._read(
            'SELECT * FROM worktree_integration_jobs WHERE worktree_session_id=? AND turn_key=?',
            (worktree_session_id, turn_key),
        )
        return rows[0] if rows else None

    def get_latest_integration_job(self, worktree_session_id):
        rows = self._read(
            """SELECT * FROM worktree_integration_jobs WHERE worktree_session_id=?
               ORDER BY created_at DESC, rowid DESC LIMIT 1""",
            (worktree_session_id,),
        )
        return rows[0] if rows else None

    @staticmethod
    def _integration_job_filter(repo_root, worktree_session_id, state, deploy_requested):
        conditions, params = [], []
        for column, value in (
            ('repo_root', str(repo_root) if repo_root is not None else None),
            ('worktree_session_id', worktree_session_id),
            ('deploy_requested', deploy_requested),
        ):
            if value is not None:
                conditions.append(f'{column}=?')
                params.append(value)
        if state is not None:
            states = (state,) if isinstance(state, str) else tuple(state)
            conditions.append('state IN (' + ', '.join('?' for _ in states) + ')' if states else '0')
            params.extend(states)
        return (' WHERE ' + ' AND '.join(conditions) if conditions else ''), params

    def list_integration_jobs(self, *, repo_root=None, worktree_session_id=None, state=None,
                              deploy_requested=None, limit=None):
        where, params = self._integration_job_filter(repo_root, worktree_session_id, state, deploy_requested)
        sql = f'SELECT * FROM worktree_integration_jobs{where} ORDER BY created_at, rowid'
        if limit is not None:
            sql += ' LIMIT ?'
            params.append(max(0, int(limit)))
        return self._read(sql, params)

    def count_integration_jobs(self, *, repo_root=None, worktree_session_id=None, state=None,
                               deploy_requested=None):
        where, params = self._integration_job_filter(repo_root, worktree_session_id, state, deploy_requested)
        rows = self._read(f'SELECT COUNT(*) AS total FROM worktree_integration_jobs{where}', params)
        return rows[0]['total'] if rows else 0

    def integration_job_stats(self, *, repo_root=None):
        where, params = self._integration_job_filter(repo_root, None, None, None)
        rows = self._read(
            f'SELECT state, COUNT(*) AS total FROM worktree_integration_jobs{where} GROUP BY state', params,
        )
        return {row['state']: row['total'] for row in rows}

    def update_integration_job(self, job_id, *, expected_state=None, **fields):
        with self._write() as conn:
            return self._update_in_tx(
                conn, 'worktree_integration_jobs', job_id,
                self._encode(fields, self._INTEGRATION_JOB_FIELDS), expected_state,
                key='job_id', status_field='state',
            )

    def patch_integration_job_meta(self, job_id, updates):
        with self._write() as conn:
            row = conn.execute(
                'SELECT meta_json FROM worktree_integration_jobs WHERE job_id=?', (job_id,),
            ).fetchone()
            if row is None:
                return None
            meta = dict(json.loads(row['meta_json']), **updates)
            return self._update_in_tx(
                conn, 'worktree_integration_jobs', job_id, {'meta_json': _json_dumps(meta)}, None,
                key='job_id',
            )

    @staticmethod
    def _lease_ttl(lease_ttl):
        if not _is_finite_number(lease_ttl) or lease_ttl <= 0:
            raise ValueError('lease_ttl must be a finite positive number')
        return lease_ttl

    @staticmethod
    def _cleanup_expired_leases_in_tx(conn, now, repo_root):
        sql = 'DELETE FROM worktree_repo_leases WHERE expires_at<=?'
        params = (now,)
        if repo_root is not None:
            sql += ' AND repo_root=?'
            params += (repo_root,)
        return conn.execute(sql, params).rowcount

    @staticmethod
    def _acquire_lease_in_tx(conn, repo_root, holder_kind, holder_id, owner_session_id, now, lease_ttl):
        cursor = conn.execute(
            """INSERT INTO worktree_repo_leases (
                   repo_root, holder_kind, holder_id, owner_session_id, acquired_at, heartbeat_at, expires_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(repo_root) DO NOTHING""",
            (repo_root, holder_kind, holder_id, owner_session_id, now, now, now + lease_ttl),
        )
        if cursor.rowcount != 1:
            return None
        return dict(conn.execute('SELECT * FROM worktree_repo_leases WHERE repo_root=?', (repo_root,)).fetchone())

    def claim_next_integration_job(self, repo_root, *, holder_id=None, lease_ttl=120.0):
        """Reserve the FIFO head and repository as one SQLite write."""
        repo_root, ttl = str(repo_root), self._lease_ttl(lease_ttl)
        with self._write() as conn:
            now = time.time()
            self._cleanup_expired_leases_in_tx(conn, now, repo_root)
            row = conn.execute(
                """SELECT job_id, worktree_session_id, bound_session_id FROM worktree_integration_jobs
                   WHERE repo_root=? AND state='queued'
                     AND NOT EXISTS (SELECT 1 FROM worktree_repo_leases WHERE repo_root=?)
                   ORDER BY created_at, rowid LIMIT 1""",
                (repo_root, repo_root),
            ).fetchone()
            if row is None:
                return None
            job_id = row['job_id']
            lease = self._acquire_lease_in_tx(
                conn, repo_root, 'merge', job_id if holder_id is None else holder_id,
                row['bound_session_id'] or row['worktree_session_id'], now, ttl,
            )
            if lease is None:
                return None
            job = self._update_in_tx(
                conn, 'worktree_integration_jobs', job_id,
                {'state': 'merging', 'blocker': None, 'message': None, 'blocked_at': None}, 'queued',
                key='job_id', status_field='state',
            )
            if job is None:
                raise RuntimeError(f'Integration job {job_id} could not be claimed')
            return job

    def acquire_repo_lease(self, repo_root, *, holder_kind, holder_id, owner_session_id=None, lease_ttl=120.0):
        repo_root, ttl = str(repo_root), self._lease_ttl(lease_ttl)
        with self._write() as conn:
            now = time.time()
            self._cleanup_expired_leases_in_tx(conn, now, repo_root)
            return self._acquire_lease_in_tx(conn, repo_root, holder_kind, holder_id, owner_session_id, now, ttl)

    def get_repo_lease(self, repo_root):
        rows = self._read(
            'SELECT * FROM worktree_repo_leases WHERE repo_root=? AND expires_at>?',
            (str(repo_root), time.time()),
        )
        return rows[0] if rows else None

    def list_repo_leases(self, *, include_expired=False):
        where = '' if include_expired else ' WHERE expires_at>?'
        return self._read(f'SELECT * FROM worktree_repo_leases{where} ORDER BY repo_root',
                          () if include_expired else (time.time(),))

    def repo_lease_stats(self):
        rows = self._read(
            'SELECT holder_kind, COUNT(*) AS total FROM worktree_repo_leases WHERE expires_at>? GROUP BY holder_kind',
            (time.time(),),
        )
        return {row['holder_kind']: row['total'] for row in rows}

    def cleanup_expired_repo_leases(self, *, repo_root=None):
        now = time.time()
        repo_root = str(repo_root) if repo_root is not None else None
        sql = 'SELECT 1 FROM worktree_repo_leases WHERE expires_at<=?'
        params = (now,)
        if repo_root is not None:
            sql += ' AND repo_root=?'
            params += (repo_root,)
        if not self._read(sql + ' LIMIT 1', params):
            return 0
        with self._write() as conn:
            return self._cleanup_expired_leases_in_tx(conn, now, repo_root)

    def renew_repo_lease(self, repo_root, *, holder_kind, holder_id, lease_ttl=120.0, acquired_at=None):
        with self._write() as conn:
            return self._renew_repo_lease_in_tx(conn, repo_root, holder_kind=holder_kind, holder_id=holder_id,
                                                lease_ttl=lease_ttl, acquired_at=acquired_at)

    def _renew_repo_lease_in_tx(self, conn, repo_root, *, holder_kind, holder_id, lease_ttl, acquired_at=None):
        now = time.time()
        sql = """UPDATE worktree_repo_leases SET heartbeat_at=?, expires_at=?
                 WHERE repo_root=? AND holder_kind=? AND holder_id=? AND expires_at>?"""
        params = (now, now + self._lease_ttl(lease_ttl), str(repo_root), holder_kind, holder_id, now)
        if acquired_at is not None:
            sql += ' AND acquired_at=?'
            params += (acquired_at,)
        return conn.execute(sql, params).rowcount == 1

    def release_repo_lease(self, repo_root, *, holder_kind, holder_id, acquired_at=None):
        with self._write() as conn:
            sql = 'DELETE FROM worktree_repo_leases WHERE repo_root=? AND holder_kind=? AND holder_id=?'
            params = (str(repo_root), holder_kind, holder_id)
            if acquired_at is not None:
                sql += ' AND acquired_at=?'
                params += (acquired_at,)
            return conn.execute(sql, params).rowcount == 1

    def upsert_repo_integrator(self, repo_root, session_id, *, title, **fields):
        values = self._encode(dict(fields, session_id=session_id, title=title), self._INTEGRATOR_FIELDS)
        assignments = ', '.join(f'{key}=excluded.{key}' for key in (*values, 'updated_at'))
        with self._write() as conn:
            now = time.time()
            values.update(repo_root=str(repo_root), created_at=now, updated_at=now)
            placeholders = ', '.join('?' for _ in values)
            conn.execute(
                f"""INSERT INTO worktree_repo_integrators ({', '.join(values)}) VALUES ({placeholders})
                    ON CONFLICT(repo_root) DO UPDATE SET {assignments}""",
                tuple(values.values()),
            )
            return self._decode(conn.execute(
                'SELECT * FROM worktree_repo_integrators WHERE repo_root=?', (str(repo_root),),
            ).fetchone())

    def get_repo_integrator(self, repo_root):
        rows = self._read('SELECT * FROM worktree_repo_integrators WHERE repo_root=?', (str(repo_root),))
        return rows[0] if rows else None

    def get_repo_integrator_by_session(self, session_id):
        rows = self._read('SELECT * FROM worktree_repo_integrators WHERE session_id=?', (session_id,))
        return rows[0] if rows else None

    def list_repo_integrators(self, *, status=None):
        return self._list('worktree_repo_integrators', status=status)

    def update_repo_integrator(self, repo_root, *, expected_status=None, **fields):
        with self._write() as conn:
            return self._update_in_tx(
                conn, 'worktree_repo_integrators', str(repo_root),
                self._encode(fields, self._INTEGRATOR_FIELDS), expected_status, key='repo_root',
            )

    def delete_repo_integrator(self, repo_root):
        with self._write() as conn:
            return conn.execute(
                'DELETE FROM worktree_repo_integrators WHERE repo_root=?', (str(repo_root),),
            ).rowcount == 1


def get_worktree_store(data_dir=None):
    """Get the Worktree domain repository for the board storage location."""
    return WorktreeStore(data_dir)


# ------------------------------------------------------------------ trusted human inputs

TRUSTED_HUMAN_SOURCES = frozenset({'board', 'board_desktop', 'desktop_native'})


def _human_input_event(row):
    event = {key: row[key] for key in (
        'event_id', 'session_id', 'request_id', 'source', 'principal', 'device_id', 'text', 'created_at',
    )}
    event.update(created_at=float(row['event_ts']), created_at_iso=row['created_at'], turn_id=row['turn_id'],
                 event_ts=float(row['event_ts']), timestamp=float(row['event_ts']),
                 provenance_verified=True, input_kind='human')
    if row['turn_id'] is not None:
        event['turn_id'] = row['turn_id']
    return event


def record_human_input_event(data_dir, *, session_id, request_id, source, text,
                             principal='', device_id=None, event_ts=None, turn_id=None):
    """Persist an already server-verified human submission; callers must verify provenance first."""
    if not isinstance(source, str) or source not in TRUSTED_HUMAN_SOURCES:
        raise ValueError('invalid human source')
    for name, value in (('session_id', session_id), ('request_id', request_id), ('text', text)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'invalid {name}')
    ts = time.time() if event_ts is None else event_ts
    if not _is_finite_number(ts):
        raise ValueError('invalid event_ts')
    ts = float(ts)
    created_at = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    if not isinstance(principal, str) or any(value is not None and not isinstance(value, str)
                                              for value in (device_id, turn_id)):
        raise ValueError('invalid human identity')
    base = resolve_data_dir(data_dir)
    ensure_migrated(base)
    with open_db(base, readonly=False) as conn:
        with write_transaction(conn):
            row = conn.execute('SELECT * FROM human_input_events WHERE session_id=? AND request_id=?',
                               (session_id, request_id)).fetchone()
            if row is None:
                cursor = conn.execute(
                    """INSERT INTO human_input_events
                    (event_id, session_id, request_id, source, input_kind, provenance_verified,
                     principal, device_id, text, event_ts, created_at, turn_id)
                    VALUES (?, ?, ?, ?, 'human', 1, ?, ?, ?, ?, ?, ?)""",
                    ('pending_' + uuid.uuid4().hex, session_id, request_id, source, principal,
                     device_id, text, ts, created_at, turn_id),
                )
                seq = cursor.lastrowid
                conn.execute('UPDATE human_input_events SET event_id=? WHERE seq=?',
                             (f'hin_{seq:012d}', seq))
                row = conn.execute('SELECT * FROM human_input_events WHERE seq=?', (seq,)).fetchone()
            return _human_input_event(row)


def list_human_input_events(data_dir, session_id, *, after_event_id=None, limit=200):
    """Read the durable ascending cursor without creating or migrating storage."""
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError('invalid session_id')
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise ValueError('invalid limit')
    limit = max(1, min(limit, 1000))
    base = resolve_data_dir(data_dir)
    if not db_exists(base):
        return []
    with open_db(base, readonly=True) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='human_input_events'").fetchone():
            return []
        after_seq = 0
        if after_event_id:
            if not isinstance(after_event_id, str):
                return []
            row = conn.execute('SELECT seq FROM human_input_events WHERE session_id=? AND event_id=?',
                               (session_id, after_event_id)).fetchone()
            if row is None:
                return []
            after_seq = row['seq']
        rows = conn.execute(
            """SELECT * FROM human_input_events WHERE session_id=? AND seq>?
            AND provenance_verified=1 AND input_kind='human'
            AND source IN ('board', 'board_desktop', 'desktop_native') ORDER BY seq ASC LIMIT ?""",
            (session_id, after_seq, limit),
        ).fetchall()
    return [_human_input_event(row) for row in rows]
