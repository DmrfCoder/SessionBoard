"""Conservative retention and capacity cleanup for ephemeral board files.

Covers:
- `<DATA_DIR>/uploads/<session_id>/*` (uploaded images for non-active, expired sessions)
- `<DATA_DIR>/uploads/.drafts/<draft_id>/*` (abandoned new-session drafts older than 24h)
- `<DATA_DIR>/handoffs/<session_id>.md` (Antigravity/CLI context handoff packs)
- `<DATA_DIR>/inline-images/*` (cached Markdown inline images)
- `<DATA_DIR>/*install-reports/<timestamp>/*` (older installation reports, always keeping newest N)

Never deletes files belonging to active/recent sessions, never follows symlinks,
and supports ``dry_run=True`` for safe inspection.
"""
import json
import os
from pathlib import Path
import shutil
import stat
import time

from tatai.storage.db import db_exists, open_db, resolve_data_dir

DEFAULT_MAX_AGE_DAYS = 30
DEFAULT_MAX_TOTAL_BYTES = 512 * 1024 * 1024  # 512 MiB
DEFAULT_DRAFT_MAX_AGE_SECONDS = 24 * 60 * 60
DEFAULT_KEEP_INSTALL_REPORTS = 5

INSTALL_REPORT_DIRS = (
    'install-reports',
    'claude-install-reports',
    'antigravity-install-reports',
    'trae-install-reports',
)


def _discover_active_sessions(base, age_cutoff):
    """Identify session IDs whose attachments must be protected from pruning."""
    active = set()
    if not db_exists(base):
        return active
    try:
        with open_db(base, readonly=True) as conn:
            rows = conn.execute(
                "SELECT session_id, status, updated_at, last_activity_at FROM observed_sessions"
            ).fetchall()
            for row in rows:
                if (
                    row['status'] == 'running'
                    or float(row['last_activity_at'] or 0) >= age_cutoff
                    or float(row['updated_at'] or 0) >= age_cutoff
                ):
                    active.add(row['session_id'])
            for row in conn.execute('SELECT session_id FROM confirmation_pending').fetchall():
                active.add(row['session_id'])
    except Exception:
        pass
    return active


def _prune_idle_worktrees(base, active_session_ids, now):
    """Protect persisted activity for storage maintenance outside the live board."""
    from tatai.core.followup_state import QUEUED_FOLLOWUPS_KV_KEY
    from tatai.core.worktree import gc_idle_worktrees
    from tatai.storage.stores import get_worktree_store

    active = set(active_session_ids or ())
    with open_db(base, readonly=True) as conn:
        rows = conn.execute("""
            SELECT session_id FROM observed_sessions
             WHERE needs_input OR status_pending
                OR status NOT IN ('completed', 'stopped', 'failed', 'cancelled', 'canceled', 'idle', 'archived')
            UNION SELECT session_id FROM confirmation_pending
            UNION SELECT session_id FROM worktree_wait_queue WHERE status IN ('waiting', 'dispatching')
        """)
        active.update(row['session_id'] for row in rows)
        queued = conn.execute('SELECT value_json FROM runtime_kv WHERE key=?', (QUEUED_FOLLOWUPS_KV_KEY,)).fetchone()
        if queued:
            requests = json.loads(queued['value_json'])
            if not isinstance(requests, dict):
                raise ValueError('Queued follow-up metadata must be an object')
            active.update(requests)
    return gc_idle_worktrees(get_worktree_store(base), active_session_ids=active, now=now, data_dir=base)


def _safe_lstat(path):
    try:
        return os.lstat(str(path))
    except OSError:
        return None


def _collect_dir_files(directory):
    """Yield `(Path, stat_result)` for regular non-symlink files inside `directory`."""
    results = []
    info = _safe_lstat(directory)
    if info is None or stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return results
    try:
        entries = list(directory.iterdir())
    except OSError:
        return results
    for entry in entries:
        einfo = _safe_lstat(entry)
        if einfo is None or stat.S_ISLNK(einfo.st_mode):
            continue
        if stat.S_ISREG(einfo.st_mode):
            results.append((entry, einfo))
        elif stat.S_ISDIR(einfo.st_mode):
            results.extend(_collect_dir_files(entry))
    return results


def _prune_empty_dirs(root):
    info = _safe_lstat(root)
    if info is None or stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return
    try:
        children = list(root.iterdir())
    except OSError:
        return
    for child in children:
        cinfo = _safe_lstat(child)
        if cinfo is None or stat.S_ISLNK(cinfo.st_mode) or not stat.S_ISDIR(cinfo.st_mode):
            continue
        _prune_empty_dirs(child)
        try:
            child.rmdir()
        except OSError:
            pass


def prune_ephemeral_files(
    data_dir=None,
    max_age_days=DEFAULT_MAX_AGE_DAYS,
    max_total_bytes=DEFAULT_MAX_TOTAL_BYTES,
    *,
    active_session_ids=None,
    draft_max_age_seconds=DEFAULT_DRAFT_MAX_AGE_SECONDS,
    keep_install_reports=DEFAULT_KEEP_INSTALL_REPORTS,
    dry_run=False,
    now=None,
):
    """Prune expired and over-quota ephemeral files under ``data_dir``.

    Args:
        data_dir: Board data directory (defaults dynamically to ``tatai.paths.DATA_DIR``).
        max_age_days: Files older than this many days (for non-active sessions) are pruned.
        max_total_bytes: Optional upper byte budget across ephemeral caches; when exceeded,
            oldest eligible non-active files are removed until within budget. Pass ``None``
            to disable size-based pruning.
        active_session_ids: Explicit iterable of protected session IDs. When omitted, active
            and recent sessions are read automatically from ``board-state.sqlite3``.
        draft_max_age_seconds: Max age for abandoned upload drafts under ``uploads/.drafts``.
        keep_install_reports: Minimum number of newest report folders to keep per report root.
        dry_run: When True, compute what would be removed without deleting anything.
        now: Override current epoch timestamp (for deterministic tests).

    Returns:
        Summary dict with ``removed_files``, ``removed_bytes``, ``kept_bytes``,
        ``skipped_active_files``, ``categories``, and ``dry_run``.
    """
    if max_age_days < 0:
        raise ValueError('max_age_days must be non-negative')
    if max_total_bytes is not None and max_total_bytes < 0:
        raise ValueError('max_total_bytes must be non-negative or None')

    base = resolve_data_dir(data_dir)
    now_ts = float(time.time() if now is None else now)
    age_cutoff = now_ts - float(max_age_days) * 86400.0
    draft_cutoff = now_ts - float(draft_max_age_seconds)

    if active_session_ids is not None:
        protected = set(active_session_ids)
    else:
        protected = _discover_active_sessions(base, age_cutoff)

    # Candidate entries: dicts with path, size, mtime, category, age_expired, protected
    entries = []
    skipped_active = 0
    categories = {
        'uploads': {'removed_files': 0, 'removed_bytes': 0, 'kept_bytes': 0},
        'drafts': {'removed_files': 0, 'removed_bytes': 0, 'kept_bytes': 0},
        'handoffs': {'removed_files': 0, 'removed_bytes': 0, 'kept_bytes': 0},
        'inline_images': {'removed_files': 0, 'removed_bytes': 0, 'kept_bytes': 0},
        'install_reports': {'removed_files': 0, 'removed_bytes': 0, 'kept_bytes': 0},
    }

    # 1. uploads/ and uploads/.drafts/
    uploads_dir = base / 'uploads'
    uinfo = _safe_lstat(uploads_dir)
    if uinfo is not None and not stat.S_ISLNK(uinfo.st_mode) and stat.S_ISDIR(uinfo.st_mode):
        try:
            top_children = list(uploads_dir.iterdir())
        except OSError:
            top_children = []
        for child in top_children:
            cinfo = _safe_lstat(child)
            if cinfo is None or stat.S_ISLNK(cinfo.st_mode):
                continue
            if child.name == '.drafts' and stat.S_ISDIR(cinfo.st_mode):
                for fpath, finfo in _collect_dir_files(child):
                    entries.append({
                        'path': fpath,
                        'size': finfo.st_size,
                        'mtime': finfo.st_mtime,
                        'category': 'drafts',
                        'age_expired': finfo.st_mtime < draft_cutoff,
                        'protected': False,
                    })
            elif stat.S_ISDIR(cinfo.st_mode):
                sid = child.name
                is_prot = sid in protected
                for fpath, finfo in _collect_dir_files(child):
                    entries.append({
                        'path': fpath,
                        'size': finfo.st_size,
                        'mtime': finfo.st_mtime,
                        'category': 'uploads',
                        'age_expired': finfo.st_mtime < age_cutoff,
                        'protected': is_prot,
                    })

    # 2. handoffs/
    handoffs_dir = base / 'handoffs'
    for fpath, finfo in _collect_dir_files(handoffs_dir):
        sid = fpath.stem
        entries.append({
            'path': fpath,
            'size': finfo.st_size,
            'mtime': finfo.st_mtime,
            'category': 'handoffs',
            'age_expired': finfo.st_mtime < age_cutoff,
            'protected': sid in protected,
        })

    # 3. inline-images/
    for fpath, finfo in _collect_dir_files(base / 'inline-images'):
        entries.append({
            'path': fpath,
            'size': finfo.st_size,
            'mtime': finfo.st_mtime,
            'category': 'inline_images',
            'age_expired': finfo.st_mtime < age_cutoff,
            'protected': False,
        })

    # 4. install-reports directories (always protect the newest `keep_install_reports` per root)
    report_dirs_to_clean = []
    for report_name in INSTALL_REPORT_DIRS:
        report_root = base / report_name
        rinfo = _safe_lstat(report_root)
        if rinfo is None or stat.S_ISLNK(rinfo.st_mode) or not stat.S_ISDIR(rinfo.st_mode):
            continue
        try:
            subdirs = []
            for sub in report_root.iterdir():
                sinfo = _safe_lstat(sub)
                if sinfo is not None and not stat.S_ISLNK(sinfo.st_mode) and stat.S_ISDIR(sinfo.st_mode):
                    subdirs.append((sub, sinfo.st_mtime))
        except OSError:
            continue
        subdirs.sort(key=lambda pair: (pair[1], pair[0].name), reverse=True)
        for idx, (subdir, _mtime) in enumerate(subdirs):
            is_recent = idx < max(0, int(keep_install_reports))
            report_dirs_to_clean.append(subdir)
            for fpath, finfo in _collect_dir_files(subdir):
                entries.append({
                    'path': fpath,
                    'size': finfo.st_size,
                    'mtime': finfo.st_mtime,
                    'category': 'install_reports',
                    'age_expired': (not is_recent) and (finfo.st_mtime < age_cutoff),
                    'protected': is_recent,
                })

    # Phase 1: mark age-expired non-protected files for removal.
    to_remove = []
    remaining = []
    for item in entries:
        if item['protected']:
            if item['age_expired']:
                skipped_active += 1
            remaining.append(item)
        elif item['age_expired']:
            to_remove.append(item)
        else:
            remaining.append(item)

    # Phase 2: enforce total byte ceiling by pruning oldest eligible non-protected files first.
    kept_total = sum(item['size'] for item in remaining)
    if max_total_bytes is not None and kept_total > max_total_bytes:
        evictable = [item for item in remaining if not item['protected']]
        evictable.sort(key=lambda item: (item['mtime'], str(item['path'])))
        evicted_paths = set()
        for item in evictable:
            if kept_total <= max_total_bytes:
                break
            to_remove.append(item)
            evicted_paths.add(item['path'])
            kept_total -= item['size']
        remaining = [item for item in remaining if item['path'] not in evicted_paths]

    removed_files = 0
    removed_bytes = 0
    removed_paths = []
    for item in to_remove:
        if not dry_run:
            try:
                item['path'].unlink(missing_ok=True)
            except OSError:
                continue
        removed_files += 1
        removed_bytes += item['size']
        removed_paths.append(str(item['path']))
        cat = categories[item['category']]
        cat['removed_files'] += 1
        cat['removed_bytes'] += item['size']

    for item in remaining:
        categories[item['category']]['kept_bytes'] += item['size']

    result = {
        'ok': True,
        'data_dir': str(base),
        'dry_run': bool(dry_run),
        'removed_files': removed_files,
        'removed_bytes': removed_bytes,
        'kept_bytes': sum(item['size'] for item in remaining),
        'skipped_active_files': skipped_active,
        'categories': categories,
    }
    if not dry_run:
        _prune_empty_dirs(uploads_dir)
        for report_name in INSTALL_REPORT_DIRS:
            _prune_empty_dirs(base / report_name)
        try:
            if (base / 'worktrees').is_dir() and db_exists(base):
                result['worktree_gc'] = _prune_idle_worktrees(base, active_session_ids, now_ts)
        except Exception as exc:
            result['worktree_gc'] = {'cleaned': [], 'skipped': [], 'errors': {'storage': str(exc)}}
    return result
