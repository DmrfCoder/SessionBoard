"""Idempotent single-transaction migration from legacy JSON state files into SQLite, plus lossless rollback."""
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import time

from tatai.hosts.origins import resolve_session_origin
from tatai.storage.db import (
    _check_safe_directory,
    _check_safe_file,
    _dir_lock,
    close_wal_keeper,
    connect,
    db_exists,
    db_path,
    open_db,
    read_regular_bytes,
    read_schema_version,
    resolve_data_dir,
    write_bytes_atomic,
    write_json_atomic,
    write_transaction,
)
from tatai.storage.errors import UnsafeStoragePathError, UnsupportedSchemaVersionError
from tatai.storage.schema import BACKUP_DIRNAME, DATA_TABLES, DB_FILENAME, SCHEMA_VERSION

SESSION_RE = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')
OBSERVED_TEXT_FIELDS = {
    'title': 1000, 'cwd': 4096, 'project_name': 500, 'native_session_id': 100,
    'turn_id': 150, 'last_event': 150, 'model': 150, 'effort': 80,
    'desktop_local_id': 80, 'launch_id': 100,
}
OBSERVED_NUMBER_FIELDS = {
    'created_at', 'updated_at', 'last_activity_at', 'last_turn_tokens',
    'last_turn_duration_ms', 'total_tokens', 'prompt_at',
}
OBSERVED_BOOL_FIELDS = {
    'created_by_board', 'app_unread', 'status_pending', 'needs_input', 'idle_receive_capable',
    'is_team_root', 'is_team_worker',
}
PLACEHOLDER_MODELS = frozenset({'synthetic', 'unknown', 'none', 'null', 'n/a', 'undefined'})
ANTIGRAVITY_TRANSPORT_MODES = frozenset({'app', 'cli'})


def clean_model_name(value):
    """Return a real model identifier, or None for empty / synthetic placeholders."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or '<' in cleaned or '>' in cleaned or cleaned.lower() in PLACEHOLDER_MODELS:
        return None
    return cleaned[:150]


def sanitize_observed_metadata(row, *, restoring=False):
    """Sanitize an observed session dict, discarding transcripts, prompts, and non-display fields."""
    if not isinstance(row, dict) or not isinstance(row.get('session_id'), str) or not SESSION_RE.fullmatch(row['session_id']):
        raise ValueError('invalid observed session identity')
    provider = row.get('provider') if row.get('provider') in {'trae', 'claude', 'antigravity'} else 'codex'
    result = {'session_id': row['session_id'], 'provider': provider, 'observed_by_board': True}
    for key, limit in OBSERVED_TEXT_FIELDS.items():
        value = row.get(key)
        if key == 'model':
            value = clean_model_name(value)
            if value is not None:
                result[key] = value[:limit]
        elif isinstance(value, str):
            result[key] = value[:limit]
    for key in OBSERVED_NUMBER_FIELDS:
        value = row.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
            result[key] = value
    for key in OBSERVED_BOOL_FIELDS:
        if isinstance(row.get(key), bool):
            result[key] = row[key]
    if 'app_unread' not in result and isinstance(row.get('unread'), bool):
        result['app_unread'] = row['unread']
    result.setdefault('native_session_id', row['session_id'])
    result.setdefault('created_at', result.get('updated_at', 0))
    result.setdefault('updated_at', result['created_at'])
    result.setdefault('last_activity_at', result['updated_at'])
    result['status'] = row.get('status') if row.get('status') in {'running', 'completed'} else 'running'
    if restoring and result['status'] == 'running' or row.get('status') not in {'running', 'completed'}:
        result['status_pending'] = True
    origin_info = resolve_session_origin(row)
    result['origin'] = origin_info['origin']
    result['endpoint'] = origin_info['endpoint']
    if origin_info.get('sub_origin'):
        result['sub_origin'] = origin_info['sub_origin']
    return result


def _is_finite_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _json_dumps(value, *, sort_keys=False):
    return json.dumps(value, ensure_ascii=False, sort_keys=sort_keys, allow_nan=False)


def upsert_observed_row_in_tx(conn, item):
    """Insert or replace one sanitized observed session row inside an active transaction."""
    clean = sanitize_observed_metadata(item, restoring=False)
    idle_cap = clean.get('idle_receive_capable')
    conn.execute(
        '''
        INSERT INTO observed_sessions(
            session_id, provider, native_session_id, title, cwd, project_name,
            status, status_pending, origin, endpoint, sub_origin,
            model, effort, turn_id, last_event, desktop_local_id, launch_id,
            created_by_board, app_unread, needs_input, idle_receive_capable,
            created_at, updated_at, last_activity_at, prompt_at,
            last_turn_tokens, last_turn_duration_ms, total_tokens, metadata_json
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(session_id) DO UPDATE SET
            provider=excluded.provider,
            native_session_id=excluded.native_session_id,
            title=excluded.title,
            cwd=excluded.cwd,
            project_name=excluded.project_name,
            status=excluded.status,
            status_pending=excluded.status_pending,
            origin=excluded.origin,
            endpoint=excluded.endpoint,
            sub_origin=excluded.sub_origin,
            model=excluded.model,
            effort=excluded.effort,
            turn_id=excluded.turn_id,
            last_event=excluded.last_event,
            desktop_local_id=excluded.desktop_local_id,
            launch_id=excluded.launch_id,
            created_by_board=excluded.created_by_board,
            app_unread=excluded.app_unread,
            needs_input=excluded.needs_input,
            idle_receive_capable=excluded.idle_receive_capable,
            created_at=excluded.created_at,
            updated_at=excluded.updated_at,
            last_activity_at=excluded.last_activity_at,
            prompt_at=excluded.prompt_at,
            last_turn_tokens=excluded.last_turn_tokens,
            last_turn_duration_ms=excluded.last_turn_duration_ms,
            total_tokens=excluded.total_tokens,
            metadata_json=excluded.metadata_json
        ''',
        (
            clean['session_id'],
            clean['provider'],
            clean['native_session_id'],
            clean.get('title'),
            clean.get('cwd'),
            clean.get('project_name'),
            clean['status'],
            1 if clean.get('status_pending') else 0,
            clean.get('origin'),
            clean.get('endpoint'),
            clean.get('sub_origin'),
            clean.get('model'),
            clean.get('effort'),
            clean.get('turn_id'),
            clean.get('last_event'),
            clean.get('desktop_local_id'),
            clean.get('launch_id'),
            1 if clean.get('created_by_board') else 0,
            1 if clean.get('app_unread') else 0,
            1 if clean.get('needs_input') else 0,
            (1 if idle_cap else 0) if isinstance(idle_cap, bool) else None,
            float(clean.get('created_at', 0)),
            float(clean.get('updated_at', 0)),
            float(clean.get('last_activity_at', 0)),
            float(clean['prompt_at']) if 'prompt_at' in clean else None,
            int(clean['last_turn_tokens']) if 'last_turn_tokens' in clean else None,
            int(clean['last_turn_duration_ms']) if 'last_turn_duration_ms' in clean else None,
            int(clean['total_tokens']) if 'total_tokens' in clean else None,
            _json_dumps(clean, sort_keys=True),
        ),
    )


# ------------------------------------------------------------------ legacy importers


def _import_observed_sessions(conn, raw, now):
    if not isinstance(raw, dict) or raw.get('version') != 1 or not isinstance(raw.get('sessions'), dict):
        raise ValueError('invalid observed-sessions.json structure')
    count = 0
    for sid, val in raw['sessions'].items():
        if not isinstance(val, dict):
            continue
        try:
            item = sanitize_observed_metadata(val, restoring=False)
        except ValueError:
            continue
        if item['session_id'] != sid:
            continue
        existing = conn.execute(
            'SELECT updated_at FROM observed_sessions WHERE session_id=?', (sid,)
        ).fetchone()
        if existing is None or float(item['updated_at']) >= float(existing['updated_at']):
            upsert_observed_row_in_tx(conn, item)
            count += 1
    return count


def _import_created_threads(conn, raw, now):
    if not isinstance(raw, dict):
        raise ValueError('invalid created-threads.json structure')
    count = 0
    for sid, task in raw.items():
        if not isinstance(sid, str) or not isinstance(task, dict) or not SESSION_RE.fullmatch(sid):
            continue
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
        count += 1
    return count


def _import_read_markers(conn, raw, now):
    if not isinstance(raw, dict):
        raise ValueError('invalid read-markers.json structure')
    count = 0
    for sid, seen_at in raw.items():
        if not isinstance(sid, str) or not _is_finite_number(seen_at):
            continue
        conn.execute(
            '''
            INSERT INTO read_markers(session_id, seen_at, updated_at) VALUES(?,?,?)
            ON CONFLICT(session_id) DO UPDATE SET
                seen_at=MAX(read_markers.seen_at, excluded.seen_at),
                updated_at=excluded.updated_at
            ''',
            (sid, float(seen_at), now),
        )
        count += 1
    return count


def _import_archived_sessions(conn, raw, now):
    if not isinstance(raw, dict):
        raise ValueError('invalid archived-sessions.json structure')
    count = 0
    for sid, archived_at in raw.items():
        if not isinstance(sid, str) or not _is_finite_number(archived_at):
            continue
        conn.execute(
            '''
            INSERT INTO archived_sessions(session_id, archived_at, updated_at) VALUES(?,?,?)
            ON CONFLICT(session_id) DO UPDATE SET
                archived_at=excluded.archived_at, updated_at=excluded.updated_at
            ''',
            (sid, float(archived_at), now),
        )
        count += 1
    return count


def _import_followup_requests(conn, raw, now):
    if not isinstance(raw, dict):
        raise ValueError('invalid followup-requests.json structure')
    count = 0
    for key, accepted_at in raw.items():
        if not isinstance(key, str) or not _is_finite_number(accepted_at):
            continue
        sid, sep, req_id = key.partition(':')
        conn.execute(
            '''
            INSERT INTO followup_requests(request_key, session_id, request_id, accepted_at)
            VALUES(?,?,?,?)
            ON CONFLICT(request_key) DO UPDATE SET
                accepted_at=MAX(followup_requests.accepted_at, excluded.accepted_at)
            ''',
            (key, sid if sep else '', req_id if sep else key, float(accepted_at)),
        )
        count += 1
    return count


def _import_observation_boundary(conn, raw, now):
    if not isinstance(raw, dict):
        raise ValueError('invalid observation-boundary.json structure')
    conn.execute(
        '''
        INSERT INTO runtime_kv(key, value_json, updated_at) VALUES(?,?,?)
        ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
        ''',
        ('observation_boundary', _json_dumps(raw), now),
    )
    return 1


def _import_antigravity_transport(conn, raw, now):
    if not isinstance(raw, dict) or raw.get('mode') not in ANTIGRAVITY_TRANSPORT_MODES:
        raise ValueError('invalid antigravity-transport.json structure')
    payload = {'mode': raw['mode']}
    if _is_finite_number(raw.get('updated_at')):
        payload['updated_at'] = float(raw['updated_at'])
    else:
        payload['updated_at'] = now
    conn.execute(
        '''
        INSERT INTO runtime_kv(key, value_json, updated_at) VALUES(?,?,?)
        ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
        ''',
        ('antigravity_transport', _json_dumps(payload), now),
    )
    return 1


def _import_session_prefs(provider):
    def _importer(conn, raw, now):
        if not isinstance(raw, dict):
            raise ValueError(f'invalid {provider}-prefs.json structure')
        count = 0
        for sid, item in raw.items():
            if not isinstance(sid, str) or not isinstance(item, dict):
                continue
            standby = item.get('standby_minutes', 0)
            standby_int = int(standby) if isinstance(standby, int) and not isinstance(standby, bool) else 0
            away = 1 if item.get('away') is True else 0
            remote_allow = 1 if item.get('remote_allow') is True else 0
            extra = {k: v for k, v in item.items() if k not in {'standby_minutes', 'away', 'remote_allow'}}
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
                (provider, sid, standby_int, away, remote_allow, _json_dumps(extra), now),
            )
            count += 1
        return count
    return _importer


def _import_usage_snapshot(provider):
    def _importer(conn, raw, now):
        if not isinstance(raw, dict):
            raise ValueError(f'invalid {provider}-plan-usage.json structure')
        sampled_at = raw.get('sampledAt')
        windows = raw.get('windows')
        if not _is_finite_number(sampled_at) or not isinstance(windows, list) or not windows:
            raise ValueError(f'invalid {provider}-plan-usage.json payload')
        sampled_val = float(sampled_at)
        existing = conn.execute(
            'SELECT sampled_at FROM usage_snapshots WHERE provider=?', (provider,)
        ).fetchone()
        if existing is not None and float(existing['sampled_at']) > sampled_val:
            return 0
        plan_tier = raw.get('planTier') if isinstance(raw.get('planTier'), str) and raw.get('planTier').strip() else None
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
            (provider, sampled_val, plan_tier, _json_dumps(raw), now),
        )
        return 1
    return _importer


def _import_confirmation_settings(conn, raw, now):
    if not isinstance(raw, dict):
        raise ValueError('invalid confirmation-settings.json structure')
    count = 0
    for sid, enabled in raw.items():
        if not isinstance(sid, str) or enabled is not True:
            continue
        conn.execute(
            '''
            INSERT INTO confirmation_settings(session_id, enabled, updated_at) VALUES(?,1,?)
            ON CONFLICT(session_id) DO UPDATE SET enabled=1, updated_at=excluded.updated_at
            ''',
            (sid, now),
        )
        count += 1
    return count


def _import_confirmation_pending(conn, raw, now):
    if not isinstance(raw, dict):
        raise ValueError('invalid confirmation-pending.json structure')
    count = 0
    for sid, state in raw.items():
        if not isinstance(sid, str) or not isinstance(state, dict):
            continue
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
        count += 1
    return count


def _import_feishu_state(conn, raw, now):
    if not isinstance(raw, dict):
        raise ValueError('invalid feishu-state.json structure')
    count = 0
    for key, val in raw.items():
        if not isinstance(key, str):
            continue
        conn.execute(
            '''
            INSERT INTO feishu_state(state_key, value_json, updated_at) VALUES(?,?,?)
            ON CONFLICT(state_key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
            ''',
            (key, _json_dumps(val), now),
        )
        count += 1
    return count


# Declarative registry of all 14 legacy runtime JSON files consolidated into board-state.sqlite3.
# Order is deterministic for reporting and single-transaction migration.
LEGACY_SPECS = (
    ('observed_sessions', 'observed-sessions.json', _import_observed_sessions),
    ('created_threads', 'created-threads.json', _import_created_threads),
    ('read_markers', 'read-markers.json', _import_read_markers),
    ('archived_sessions', 'archived-sessions.json', _import_archived_sessions),
    ('followup_requests', 'followup-requests.json', _import_followup_requests),
    ('observation_boundary', 'observation-boundary.json', _import_observation_boundary),
    ('claude_prefs', 'claude-prefs.json', _import_session_prefs('claude')),
    ('antigravity_prefs', 'antigravity-prefs.json', _import_session_prefs('antigravity')),
    ('antigravity_transport', 'antigravity-transport.json', _import_antigravity_transport),
    ('claude_usage', 'claude-plan-usage.json', _import_usage_snapshot('claude')),
    ('antigravity_usage', 'antigravity-plan-usage.json', _import_usage_snapshot('antigravity')),
    ('confirmation_settings', 'confirmation-settings.json', _import_confirmation_settings),
    ('confirmation_pending', 'confirmation-pending.json', _import_confirmation_pending),
    ('feishu_state', 'feishu-state.json', _import_feishu_state),
)

LEGACY_SPECS_BY_KIND = {kind: (filename, fn) for kind, filename, fn in LEGACY_SPECS}
LEGACY_FILENAMES = tuple(filename for _, filename, _ in LEGACY_SPECS)
# Statusline scripts installed standalone in <DATA_DIR> may periodically rewrite these
# cache files outside the board process; they are migrated on initial/explicit migration,
# while live updates are ingested by `sync_usage_from_json` without creating backup spam.
EXTERNAL_CACHE_FILENAMES = frozenset({'claude-plan-usage.json', 'antigravity-plan-usage.json'})


def _discover_candidates(base, extra_sources=None, *, include_external_caches=True):
    """Return list of `(kind, record_key, path, importer)` for existing legacy JSON files."""
    candidates = []
    seen_paths = set()
    for kind, filename, importer in LEGACY_SPECS:
        if not include_external_caches and filename in EXTERNAL_CACHE_FILENAMES:
            continue
        path = base / filename
        if os.path.lexists(str(path)):
            resolved_key = str(path)
            seen_paths.add(resolved_key)
            candidates.append((kind, filename, path, importer))
    if extra_sources:
        for kind, raw_path in extra_sources.items():
            if raw_path is None or kind not in LEGACY_SPECS_BY_KIND:
                continue
            path = Path(raw_path)
            if not include_external_caches and path.name in EXTERNAL_CACHE_FILENAMES:
                continue
            key = str(path)
            if key in seen_paths or not os.path.lexists(key):
                continue
            seen_paths.add(key)
            _, importer = LEGACY_SPECS_BY_KIND[kind]
            candidates.append((kind, path.name, path, importer))
    return candidates


def has_pending_legacy_files(data_dir=None, *, extra_sources=None, include_external_caches=True):
    """Fast check whether any migratable legacy JSON file exists in ``data_dir``."""
    base = resolve_data_dir(data_dir)
    if not base.is_dir():
        return False
    return bool(_discover_candidates(base, extra_sources=extra_sources, include_external_caches=include_external_caches))


def _create_backup_dir(base):
    backups_root = base / BACKUP_DIRNAME
    _check_safe_directory(backups_root, create=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    candidate = backups_root / stamp
    if os.path.lexists(str(candidate)):
        for idx in range(1, 1000):
            alt = backups_root / f'{stamp}-{idx:03d}'
            if not os.path.lexists(str(alt)):
                candidate = alt
                break
        else:
            candidate = backups_root / f'{stamp}-{secrets.token_hex(4)}'
    _check_safe_directory(candidate, create=True)
    return candidate


def migrate_legacy_files(data_dir=None, *, extra_sources=None, remove_originals=True, include_external_caches=True):
    """Atomically import all present legacy JSON files in ``data_dir`` into ``board-state.sqlite3``.

    - All valid files are imported in a single SQLite ``BEGIN IMMEDIATE`` transaction.
    - Raw original bytes are backed up to ``<data_dir>/json-backups/<timestamp>/<filename>`` (0600)
      before the originals are removed.
    - Corrupt JSON files are backed up, recorded as ``corrupt_skipped`` in ``migrated_files``,
      and never abort startup or prevent valid files from migrating.
    - Re-running on an already migrated directory is strictly idempotent.
    """
    base = resolve_data_dir(data_dir)
    with _dir_lock(base):
        conn = connect(base, readonly=False)
        try:
            candidates = _discover_candidates(
                base, extra_sources=extra_sources, include_external_caches=include_external_caches
            )
            if not candidates:
                return {
                    'ok': True,
                    'data_dir': str(base),
                    'db_path': str(db_path(base)),
                    'migrated': {},
                    'corrupt_skipped': {},
                    'unsafe_skipped': {},
                    'already_imported': [],
                    'backup_dir': None,
                    'changed': False,
                }

            migrated = {}
            corrupt_skipped = {}
            unsafe_skipped = {}
            already_imported = []
            to_unlink = []
            backup_dir = None
            now = time.time()

            with write_transaction(conn):
                # Re-discover inside BEGIN IMMEDIATE so concurrent migrations serialize cleanly.
                candidates = _discover_candidates(
                    base, extra_sources=extra_sources, include_external_caches=include_external_caches
                )
                existing_rows = {
                    row['filename']: dict(row)
                    for row in conn.execute('SELECT * FROM migrated_files').fetchall()
                }
                for kind, record_name, path, importer in candidates:
                    try:
                        loaded = read_regular_bytes(path)
                    except UnsafeStoragePathError as exc:
                        unsafe_skipped[record_name] = str(exc)
                        conn.execute(
                            '''
                            INSERT INTO migrated_files(filename, status, source_sha256, source_mtime_ns, backup_path, row_count, error, migrated_at)
                            VALUES(?,?,?,?,?,?,?,?)
                            ON CONFLICT(filename) DO UPDATE SET
                                status=excluded.status, error=excluded.error, migrated_at=excluded.migrated_at
                            ''',
                            (record_name, 'unsafe_skipped', None, None, None, 0, str(exc)[:300], now),
                        )
                        continue
                    except OSError as exc:
                        corrupt_skipped[record_name] = str(exc)[:300]
                        continue
                    if loaded is None:
                        continue  # unlinked by a concurrent migrator right before we acquired the lock
                    raw_bytes, info = loaded
                    sha = hashlib.sha256(raw_bytes).hexdigest()
                    mtime_ns = info.st_mtime_ns
                    prev = existing_rows.get(record_name)
                    if (
                        prev is not None
                        and prev.get('source_sha256') == sha
                        and prev.get('status') in {'migrated', 'corrupt_skipped', 'empty'}
                    ):
                        already_imported.append(record_name)
                        prev_backup = prev.get('backup_path')
                        if remove_originals and prev_backup and Path(prev_backup).is_file():
                            to_unlink.append((path, Path(prev_backup)))
                        continue

                    if backup_dir is None:
                        backup_dir = _create_backup_dir(base)
                    backup_file = backup_dir / record_name
                    write_bytes_atomic(backup_file, raw_bytes, mode=0o600)

                    try:
                        parsed = json.loads(raw_bytes.decode('utf-8'))
                        row_count = int(importer(conn, parsed, now))
                    except (UnicodeDecodeError, ValueError, TypeError, KeyError) as exc:
                        err = f'{type(exc).__name__}: {str(exc)[:240]}'
                        corrupt_skipped[record_name] = err
                        conn.execute(
                            '''
                            INSERT INTO migrated_files(filename, status, source_sha256, source_mtime_ns, backup_path, row_count, error, migrated_at)
                            VALUES(?,?,?,?,?,?,?,?)
                            ON CONFLICT(filename) DO UPDATE SET
                                status=excluded.status, source_sha256=excluded.source_sha256,
                                source_mtime_ns=excluded.source_mtime_ns, backup_path=excluded.backup_path,
                                row_count=excluded.row_count, error=excluded.error, migrated_at=excluded.migrated_at
                            ''',
                            (record_name, 'corrupt_skipped', sha, mtime_ns, str(backup_file), 0, err, now),
                        )
                        if remove_originals:
                            to_unlink.append((path, backup_file))
                        continue

                    migrated[record_name] = {'kind': kind, 'rows': row_count, 'backup': str(backup_file)}
                    conn.execute(
                        '''
                        INSERT INTO migrated_files(filename, status, source_sha256, source_mtime_ns, backup_path, row_count, error, migrated_at)
                        VALUES(?,?,?,?,?,?,?,?)
                        ON CONFLICT(filename) DO UPDATE SET
                            status=excluded.status, source_sha256=excluded.source_sha256,
                            source_mtime_ns=excluded.source_mtime_ns, backup_path=excluded.backup_path,
                            row_count=excluded.row_count, error=NULL, migrated_at=excluded.migrated_at
                        ''',
                        (record_name, 'migrated', sha, mtime_ns, str(backup_file), row_count, None, now),
                    )
                    if remove_originals:
                        to_unlink.append((path, backup_file))

            # Unlink originals ONLY after the SQLite transaction has committed and backup exists.
            for original_path, backup_file in to_unlink:
                if backup_file.is_file():
                    try:
                        original_path.unlink(missing_ok=True)
                    except OSError:
                        pass

            return {
                'ok': True,
                'data_dir': str(base),
                'db_path': str(db_path(base)),
                'migrated': migrated,
                'corrupt_skipped': corrupt_skipped,
                'unsafe_skipped': unsafe_skipped,
                'already_imported': already_imported,
                'backup_dir': str(backup_dir) if backup_dir is not None else None,
                'changed': bool(migrated or corrupt_skipped),
            }
        finally:
            conn.close()


def ensure_migrated(data_dir=None, *, extra_sources=None, create_if_empty=False):
    """Fast-path automatic migration guard used before reading or writing consolidated state.

    - On first open (before ``board-state.sqlite3`` exists), migrates all 14 legacy JSON files.
    - Once ``board-state.sqlite3`` already exists, ignores external statusline cache files
      (``*-plan-usage.json``) so periodic statusline refreshes are ingested via
      ``sync_usage_from_json`` without creating repeated backup directories.
    - If no legacy JSON files exist and ``create_if_empty`` is False, avoids unnecessary write locks.
    """
    base = resolve_data_dir(data_dir)
    include_caches = not db_exists(base)
    if has_pending_legacy_files(base, extra_sources=extra_sources, include_external_caches=include_caches):
        return migrate_legacy_files(
            base,
            extra_sources=extra_sources,
            remove_originals=True,
            include_external_caches=include_caches,
        )
    if create_if_empty and not db_exists(base):
        with open_db(base, readonly=False):
            pass
    return None


# ------------------------------------------------------------------ rollback export


def rollback_to_json(data_dir=None):
    """Export the full current SQLite state back into legacy JSON files (0600 atomic writes)
    and archive ``board-state.sqlite3`` as ``board-state.sqlite3.rolled-back.<ts>``.
    """
    base = resolve_data_dir(data_dir)
    target = db_path(base)
    with _dir_lock(base):
        if not db_exists(base):
            raise FileNotFoundError(f'database not found: {target}')

        # Open read-write so we can run a clean WAL checkpoint before renaming.
        # Schema version > SCHEMA_VERSION is refused inside connect().
        conn = connect(base, readonly=False)
        exported = {}
        try:
            migrated_ok = {
                row['filename']
                for row in conn.execute("SELECT filename FROM migrated_files WHERE status='migrated'").fetchall()
            }

            # 1. observed-sessions.json
            obs_rows = conn.execute('SELECT session_id, metadata_json FROM observed_sessions ORDER BY session_id').fetchall()
            if obs_rows or 'observed-sessions.json' in migrated_ok:
                sessions_map = {}
                for row in obs_rows:
                    sessions_map[row['session_id']] = json.loads(row['metadata_json'])
                write_json_atomic(base / 'observed-sessions.json', {'version': 1, 'sessions': sessions_map}, sort_keys=True)
                exported['observed-sessions.json'] = len(sessions_map)

            # 2. created-threads.json
            ct_rows = conn.execute('SELECT session_id, payload_json FROM created_threads ORDER BY session_id').fetchall()
            if ct_rows or 'created-threads.json' in migrated_ok:
                ct_map = {row['session_id']: json.loads(row['payload_json']) for row in ct_rows}
                write_json_atomic(base / 'created-threads.json', ct_map)
                exported['created-threads.json'] = len(ct_map)

            # 3. read-markers.json
            rm_rows = conn.execute('SELECT session_id, seen_at FROM read_markers ORDER BY session_id').fetchall()
            if rm_rows or 'read-markers.json' in migrated_ok:
                rm_map = {row['session_id']: row['seen_at'] for row in rm_rows}
                write_json_atomic(base / 'read-markers.json', rm_map)
                exported['read-markers.json'] = len(rm_map)

            # 4. archived-sessions.json
            ar_rows = conn.execute('SELECT session_id, archived_at FROM archived_sessions ORDER BY session_id').fetchall()
            if ar_rows or 'archived-sessions.json' in migrated_ok:
                ar_map = {row['session_id']: row['archived_at'] for row in ar_rows}
                write_json_atomic(base / 'archived-sessions.json', ar_map)
                exported['archived-sessions.json'] = len(ar_map)

            # 5. followup-requests.json
            fr_rows = conn.execute('SELECT request_key, accepted_at FROM followup_requests ORDER BY accepted_at DESC').fetchall()
            if fr_rows or 'followup-requests.json' in migrated_ok:
                fr_map = {row['request_key']: row['accepted_at'] for row in fr_rows}
                write_json_atomic(base / 'followup-requests.json', fr_map)
                exported['followup-requests.json'] = len(fr_map)

            # 6 & 9. runtime_kv -> observation-boundary.json, antigravity-transport.json
            kv_rows = {row['key']: json.loads(row['value_json']) for row in conn.execute('SELECT key, value_json FROM runtime_kv').fetchall()}
            if 'observation_boundary' in kv_rows:
                write_json_atomic(base / 'observation-boundary.json', kv_rows['observation_boundary'])
                exported['observation-boundary.json'] = 1
            if 'antigravity_transport' in kv_rows:
                write_json_atomic(base / 'antigravity-transport.json', kv_rows['antigravity_transport'])
                exported['antigravity-transport.json'] = 1

            # 7 & 8. session_prefs -> claude-prefs.json, antigravity-prefs.json
            for provider, fname in (('claude', 'claude-prefs.json'), ('antigravity', 'antigravity-prefs.json')):
                pref_rows = conn.execute(
                    'SELECT session_id, standby_minutes, away, remote_allow, extra_json '
                    'FROM session_prefs WHERE provider=? ORDER BY session_id',
                    (provider,),
                ).fetchall()
                if pref_rows or fname in migrated_ok:
                    prefs_map = {}
                    for row in pref_rows:
                        entry = json.loads(row['extra_json']) if row['extra_json'] else {}
                        if not isinstance(entry, dict):
                            entry = {}
                        entry['standby_minutes'] = int(row['standby_minutes'])
                        entry['away'] = bool(row['away'])
                        entry['remote_allow'] = bool(row['remote_allow'])
                        prefs_map[row['session_id']] = entry
                    write_json_atomic(base / fname, prefs_map)
                    exported[fname] = len(prefs_map)

            # 10 & 11. usage_snapshots -> claude-plan-usage.json, antigravity-plan-usage.json
            for provider, fname in (('claude', 'claude-plan-usage.json'), ('antigravity', 'antigravity-plan-usage.json')):
                row = conn.execute(
                    'SELECT payload_json FROM usage_snapshots WHERE provider=?', (provider,)
                ).fetchone()
                if row is not None:
                    write_json_atomic(base / fname, json.loads(row['payload_json']))
                    exported[fname] = 1

            # 12. confirmation-settings.json
            cs_rows = conn.execute(
                'SELECT session_id FROM confirmation_settings WHERE enabled=1 ORDER BY session_id'
            ).fetchall()
            if cs_rows or 'confirmation-settings.json' in migrated_ok:
                cs_map = {row['session_id']: True for row in cs_rows}
                write_json_atomic(base / 'confirmation-settings.json', cs_map)
                exported['confirmation-settings.json'] = len(cs_map)

            # 13. confirmation-pending.json
            cp_rows = conn.execute(
                'SELECT session_id, payload_json FROM confirmation_pending ORDER BY session_id'
            ).fetchall()
            if cp_rows or 'confirmation-pending.json' in migrated_ok:
                cp_map = {row['session_id']: json.loads(row['payload_json']) for row in cp_rows}
                write_json_atomic(base / 'confirmation-pending.json', cp_map)
                exported['confirmation-pending.json'] = len(cp_map)

            # 14. feishu-state.json
            fs_rows = conn.execute('SELECT state_key, value_json FROM feishu_state ORDER BY state_key').fetchall()
            if fs_rows:
                fs_map = {row['state_key']: json.loads(row['value_json']) for row in fs_rows}
                write_json_atomic(base / 'feishu-state.json', fs_map, indent=2, trailing_newline=True)
                exported['feishu-state.json'] = len(fs_map)

            # Checkpoint WAL so the archived database file contains all committed pages.
            conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        finally:
            conn.close()

        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        close_wal_keeper(base)
        archived = base / f'{DB_FILENAME}.rolled-back.{stamp}'
        if os.path.lexists(str(archived)):
            archived = base / f'{DB_FILENAME}.rolled-back.{stamp}-{secrets.token_hex(3)}'
        os.replace(str(target), str(archived))
        try:
            os.chmod(str(archived), 0o600)
        except OSError:
            pass
        for suffix in ('-wal', '-shm'):
            sidecar = Path(str(target) + suffix)
            try:
                sidecar.unlink(missing_ok=True)
            except OSError:
                pass

        return {
            'ok': True,
            'data_dir': str(base),
            'archived_db': str(archived),
            'exported_files': exported,
            'total_files': len(exported),
        }


# ------------------------------------------------------------------ inspection / status


def storage_status(data_dir=None):
    """Read-only health and inventory report for `<data_dir>/board-state.sqlite3`."""
    base = resolve_data_dir(data_dir)
    target = db_path(base)
    exists = db_exists(base)
    main_bytes = target.stat().st_size if exists else 0
    wal_path = Path(str(target) + '-wal')
    shm_path = Path(str(target) + '-shm')
    wal_bytes = wal_path.stat().st_size if wal_path.is_file() and not wal_path.is_symlink() else 0
    shm_bytes = shm_path.stat().st_size if shm_path.is_file() and not shm_path.is_symlink() else 0

    tables = {}
    migrated_files = {}
    schema_version = None
    journal_mode = None
    schema_error = None
    if exists:
        try:
            with open_db(base, readonly=True) as conn:
                schema_version = read_schema_version(conn)
                journal_mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
                existing_tables = {
                    row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                for tbl in DATA_TABLES:
                    if tbl in existing_tables:
                        tables[tbl] = int(conn.execute(f'SELECT COUNT(*) FROM {tbl}').fetchone()[0])
                    else:
                        tables[tbl] = 0
                if 'migrated_files' in existing_tables:
                    for row in conn.execute('SELECT * FROM migrated_files ORDER BY filename').fetchall():
                        migrated_files[row['filename']] = {
                            'status': row['status'],
                            'row_count': row['row_count'],
                            'backup_path': row['backup_path'],
                            'error': row['error'],
                            'migrated_at': row['migrated_at'],
                        }
        except UnsupportedSchemaVersionError as exc:
            schema_version = exc.db_version
            schema_error = str(exc)

    backups_root = base / BACKUP_DIRNAME
    backup_dirs = []
    if backups_root.is_dir() and not backups_root.is_symlink():
        try:
            backup_dirs = sorted(entry.name for entry in backups_root.iterdir() if entry.is_dir())
        except OSError:
            backup_dirs = []

    pending_legacy = [
        filename for _, filename, _, _ in _discover_candidates(base)
    ]

    hosts_db = base / 'session-hosts.sqlite3'
    hosts_exists = hosts_db.is_file() and not hosts_db.is_symlink()
    hosts_size = hosts_db.stat().st_size if hosts_exists else 0

    report = {
        'ok': schema_error is None,
        'data_dir': str(base),
        'db_path': str(target),
        'db_exists': exists,
        'db_size_bytes': main_bytes + wal_bytes + shm_bytes,
        'db_main_bytes': main_bytes,
        'db_wal_bytes': wal_bytes,
        'schema_version': schema_version,
        'supported_schema_version': SCHEMA_VERSION,
        'journal_mode': journal_mode,
        'tables': tables,
        'migrated_files': migrated_files,
        'pending_legacy_files': pending_legacy,
        'backup_dirs': backup_dirs,
        'session_hosts_db': {
            'path': str(hosts_db),
            'exists': hosts_exists,
            'size_bytes': hosts_size,
        },
    }
    if schema_error is not None:
        report['error'] = schema_error
    return report
