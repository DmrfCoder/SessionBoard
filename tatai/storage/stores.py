"""Domain storage repositories backed by `<DATA_DIR>/board-state.sqlite3`."""
import json
import math
import os
from pathlib import Path
import time

from tatai.storage.db import (
    _dir_lock,
    db_exists,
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
            with write_transaction(conn):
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


def get_kv(data_dir, key, default=None, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    if not _prepare_read(base, extra_sources=extra_sources):
        return default
    with open_db(base, readonly=True) as conn:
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
    now = time.time()
    with open_db(base, readonly=False) as conn:
        with write_transaction(conn):
            conn.execute(
                '''
                INSERT INTO runtime_kv(key, value_json, updated_at) VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
                ''',
                (key, _json_dumps(value), now),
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


def get_all_session_prefs(data_dir, provider, *, extra_sources=None):
    base = resolve_data_dir(data_dir)
    if not _prepare_read(base, extra_sources=extra_sources):
        return {}
    with open_db(base, readonly=True) as conn:
        rows = conn.execute(
            'SELECT session_id, standby_minutes, away, remote_allow, extra_json FROM session_prefs WHERE provider=?',
            (provider,),
        ).fetchall()
    return {row['session_id']: _decode_pref_row(row) for row in rows}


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
