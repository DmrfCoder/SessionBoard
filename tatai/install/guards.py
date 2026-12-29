"""Stdlib-only read-only install/upgrade/restart guards for active Multi-Agent Team runs."""
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import time

DEFAULT_MAX_AGE_SECONDS = 7200


class ActiveTeamRunsError(RuntimeError):
    """Raised when active multi-agent team runs block a guarded install, upgrade, or restart."""

    def __init__(self, message, *, runs=()):
        super().__init__(message)
        self.runs = [dict(r) for r in (runs or ())]


def _query_team_session_rows(db_path):
    db_path = db_path.resolve()
    read_uri = f'{db_path.as_uri()}?mode=ro'
    wal = db_path.with_name(db_path.name + '-wal')

    def query(uri):
        with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as conn:
            no_ckpt = getattr(sqlite3, 'SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE', None)
            if no_ckpt is not None and hasattr(conn, 'setconfig'):
                try:
                    conn.setconfig(no_ckpt, True)
                except sqlite3.Error:
                    pass
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA query_only=ON')
            return conn.execute(
                'SELECT root_session_id, config_json, state_json, updated_at '
                'FROM team_sessions ORDER BY updated_at DESC'
            ).fetchall()

    def checkpointed_snapshot():
        try:
            if wal.stat().st_size != 0:
                return None
        except FileNotFoundError:
            pass
        # Also detect commits checkpointed into the main file during the read.
        info = db_path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    for delay in (0.05, 0.1):
        try:
            return query(read_uri)
        except sqlite3.OperationalError:
            time.sleep(delay)

    try:
        return query(read_uri)
    except sqlite3.OperationalError:
        # An immutable reader can miss uncheckpointed commits in a live WAL.
        snapshot = checkpointed_snapshot()
        if snapshot is None:
            raise
        try:
            rows = query(f'{read_uri}&immutable=1')
        except sqlite3.OperationalError:
            if checkpointed_snapshot() == snapshot:
                raise
        else:
            if checkpointed_snapshot() == snapshot:
                return rows
        return query(read_uri)


def _resolve_active_role_name(config, state, active_role_id):
    if isinstance(config, dict) and active_role_id:
        roles = config.get('roles')
        if isinstance(roles, list):
            for role in roles:
                if not isinstance(role, dict):
                    continue
                if role.get('id') == active_role_id or role.get('mention') == active_role_id:
                    name = role.get('name')
                    if isinstance(name, str) and name.strip():
                        return name.strip()
    raw_name = state.get('active_role_name') if isinstance(state, dict) else None
    if isinstance(raw_name, str) and raw_name.strip():
        return raw_name.strip()
    return None


def _collect_active_role_names(config, state, active_role_id, active_role_name):
    """Collect unique ordered display names for active parallel or single roles."""
    names = []
    seen = set()
    raw_slots = state.get('active_roles') if isinstance(state, dict) else None
    if isinstance(raw_slots, list):
        for slot in raw_slots:
            if not isinstance(slot, dict):
                continue
            rid = slot.get('role_id')
            rid = rid.strip() if isinstance(rid, str) and rid.strip() else None
            raw_name = slot.get('role_name')
            display = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
            if not display and rid:
                fallback_state = state if rid == active_role_id else slot
                display = _resolve_active_role_name(config, fallback_state, rid) or rid
            if display and display not in seen:
                seen.add(display)
                names.append(display)
    if not names:
        fallback = active_role_name or active_role_id
        if fallback:
            names.append(fallback)
    return names


def list_active_team_runs(data_dir, *, max_age_seconds=DEFAULT_MAX_AGE_SECONDS, now=None):
    """Return active running multi-agent team runs from `<data_dir>/teams.sqlite3` strictly read-only."""
    return _list_active_team_runs(data_dir, max_age_seconds, now, strict=False)


def _list_active_team_runs(data_dir, max_age_seconds, now, *, strict):
    if data_dir is None:
        return []
    db_path = Path(data_dir) / 'teams.sqlite3'
    try:
        if db_path.is_symlink():
            raise OSError(f'Unexpected team database symlink: {db_path}')
        db_path.stat()
        if not db_path.is_file():
            raise OSError(f'Expected a regular team database: {db_path}')
    except FileNotFoundError:
        return []
    except OSError:
        if not strict:
            return []
        raise

    now_ts = float(time.time() if now is None else now)
    cutoff = None
    if max_age_seconds is not None:
        cutoff = now_ts - max(0.0, float(max_age_seconds))

    try:
        rows = _query_team_session_rows(db_path)
    except (sqlite3.Error, OSError, ValueError) as exc:
        if not strict or str(exc) == 'no such table: team_sessions':
            return []
        raise RuntimeError(f'Cannot read team database {db_path}: {exc}') from exc

    active = []
    for row in rows:
        updated_at = row['updated_at']
        if (
            not isinstance(updated_at, (int, float))
            or isinstance(updated_at, bool)
            or not math.isfinite(updated_at)
        ):
            continue
        if cutoff is not None and updated_at < cutoff:
            continue
        try:
            state = json.loads(row['state_json'])
        except (TypeError, ValueError):
            continue
        if not isinstance(state, dict) or state.get('status') != 'running':
            continue
        try:
            config = json.loads(row['config_json'])
        except (TypeError, ValueError):
            config = {}
        active_role_id = state.get('active_role_id')
        if not isinstance(active_role_id, str) or not active_role_id.strip():
            active_role_id = None
        active_role_name = _resolve_active_role_name(config, state, active_role_id)
        active_roles = _collect_active_role_names(config, state, active_role_id, active_role_name)
        if len(active_roles) >= 2:
            active_role_name = '并行：' + '、'.join(active_roles)
        brief = state.get('active_task_brief')
        if isinstance(brief, str):
            brief = ' '.join(brief.split())[:120] or None
        else:
            brief = None
        active.append({
            'session_id': row['root_session_id'],
            'active_role_id': active_role_id,
            'active_role_name': active_role_name,
            'active_roles': active_roles,
            'active_task_brief': brief,
            'updated_at': float(updated_at),
        })
    return active


def default_tower_data_dirs(home=None, profile='tower'):
    """Return the bundled app's data directory followed by the compatibility directory."""
    home = Path(home).expanduser() if home is not None else Path.home()
    legacy = home / '.codex' / 'session-board-ui'
    primary = {
        'tower': home / 'Library' / 'Application Support' / 'Tower',
        'tatai': home / 'Library' / 'Application Support' / 'Tatai',
        'legacy': legacy,
    }[profile]
    return list(dict.fromkeys(path.resolve() for path in (primary, legacy)))


def list_active_team_runs_multi(data_dirs, *, max_age_seconds=DEFAULT_MAX_AGE_SECONDS,
                                now=None, exclude_session_ids=()):
    """Merge active runs across directories, raising if an existing database is unreadable."""
    now = time.time() if now is None else now
    excluded = set(exclude_session_ids)
    active = {}
    directories = dict.fromkeys(Path(path).expanduser().resolve() for path in data_dirs)
    for data_dir in directories:
        for run in _list_active_team_runs(data_dir, max_age_seconds, now, strict=True):
            session_id = run['session_id']
            if session_id in excluded:
                continue
            previous = active.get(session_id)
            if previous is None or run['updated_at'] > previous['updated_at']:
                active[session_id] = dict(run, data_dir=str(data_dir))
    return sorted(active.values(), key=lambda run: run['updated_at'], reverse=True)


def format_active_team_warning(runs):
    """Build a concise Chinese human-readable warning summarizing active multi-agent runs."""
    if not runs:
        return ''
    parts = []
    for run in runs[:5]:
        if not isinstance(run, dict):
            continue
        roles_list = [
            r.strip() for r in (run.get('active_roles') or [])
            if isinstance(r, str) and r.strip()
        ]
        raw_role_name = run.get('active_role_name')
        if len(roles_list) >= 2 and not (isinstance(raw_role_name, str) and raw_role_name.startswith('并行：')):
            role = '并行：' + '、'.join(roles_list)
        else:
            role = raw_role_name or run.get('active_role_id') or (roles_list[0] if roles_list else None) or '多智能体成员'
        brief = run.get('active_task_brief')
        if isinstance(brief, str) and brief.strip():
            short_brief = brief.strip()
            if len(short_brief) > 48:
                short_brief = short_brief[:47].rstrip() + '…'
            parts.append(f'{role}（{short_brief}）')
        else:
            parts.append(str(role))
    suffix = f' 等 {len(runs)} 项' if len(runs) > 5 else ''
    detail = '：' + '；'.join(parts) + suffix if parts else ''
    return (
        f'当前仍有 {len(runs)} 个多智能体团队任务正在执行中{detail}。'
        '升级或重启服务会中断正在运行的后台进程。'
    )
