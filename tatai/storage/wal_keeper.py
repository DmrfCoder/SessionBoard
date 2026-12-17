"""Lightweight SQLite WAL keeper connections and per-inode schema-init tracking.

In SQLite WAL mode, closing the final open connection to a database checkpoints
and unlinks `-wal` and `-shm`. If short-lived connections open and close on
every query (even read-only SELECTs), SQLite repeatedly creates, zero-fills
(32 KiB `unixShmMap -> pwrite`), and unlinks `-shm`, generating tens of MB/s of
disk writes and flooding macOS `fseventsd` / Spotlight.

Holding one idle, read-only (`PRAGMA query_only=ON`, `isolation_level=None`, no
active transaction) keeper connection per active WAL database prevents `-shm`
from being unlinked between short-lived queries without blocking WAL
auto-checkpointing (`PASSIVE` checkpoints proceed with `busy=0`).
"""
import atexit
from collections import OrderedDict
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time

from tatai.storage.schema import DB_FILENAME, SCHEMA_VERSION
from tatai.storage.conn_pool import close_pooled_connections

MAX_KEEPERS = 8
MAX_SCHEMA_ENTRIES = 64
JOURNAL_SIZE_LIMIT_BYTES = 4 * 1024 * 1024

_LOCK = threading.Lock()
_KEEPERS = OrderedDict()       # resolved_path_str -> (identity, sqlite3.Connection)
_SCHEMA_READY = OrderedDict()  # (namespace, resolved_path_str) -> identity
_LAST_TRUNCATE_ATTEMPT = OrderedDict()
_WAL_ORIGINS = OrderedDict()   # resolved_path_str -> (database inode, sidecar inodes)


def _safe_lstat(path):
    try:
        return os.lstat(str(path))
    except OSError:
        return None


def _regular_owned_identity(path):
    """Return ``(st_dev, st_ino, info)`` for a regular, current-user-owned file, else ``None``."""
    info = _safe_lstat(path)
    if info is None:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    if info.st_uid != os.getuid():
        return None
    return (info.st_dev, info.st_ino), info


def _resolve_key(path):
    target = Path(path)
    try:
        return str(target.resolve())
    except OSError:
        return str(target)


def file_signature(path):
    """Return ``(st_dev, st_ino, st_mtime_ns, st_size)`` for ``path``, or ``None`` if absent."""
    try:
        st = os.stat(str(path))
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def db_and_wal_signature(path):
    """Return combined ``(main_sig, wal_sig)`` fingerprint for a SQLite DB and its WAL sidecar."""
    target = Path(path)
    return (file_signature(target), file_signature(Path(str(target) + '-wal')))


def harden_db_permissions(path):
    """Ensure SQLite DB and WAL/SHM sidecars are owner-only (0600) without redundant chmods."""
    target = Path(path)
    for suffix in ('', '-wal', '-shm'):
        candidate = Path(str(target) + suffix)
        info = _safe_lstat(candidate)
        if info is None:
            continue
        if not stat.S_ISLNK(info.st_mode) and stat.S_ISREG(info.st_mode) and (info.st_mode & 0o077):
            try:
                os.chmod(str(candidate), 0o600)
            except OSError:
                pass


def is_wal_header(path):
    """True when ``path`` is a regular SQLite file whose header marks WAL mode (bytes 18-19 == 2,2)."""
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(str(path), flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return False
            hdr = os.pread(fd, 24, 0)
        finally:
            os.close(fd)
    except OSError:
        return False
    return len(hdr) >= 20 and hdr[:16] == b'SQLite format 3\x00' and hdr[18] == 2 and hdr[19] == 2


def _close_quietly(conn):
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        pass


def _safe_sidecars(target):
    for suffix in ('-wal', '-shm', '-journal'):
        sidecar = Path(str(target) + suffix)
        try:
            info = os.lstat(sidecar)
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            return False
    return True


def maybe_truncate_wal(path, *, max_wal_bytes=6 * 1024 * 1024, min_interval=60.0) -> bool:
    """Attempt a short, throttled WAL checkpoint. Call outside application locks."""
    target = Path(path)
    conn = None
    try:
        if os.stat(str(target) + '-wal', follow_symlinks=False).st_size <= max_wal_bytes:
            return False
        if _regular_owned_identity(target) is None:
            return False
        key = _resolve_key(target)
        now = time.monotonic()
        with _LOCK:
            last = _LAST_TRUNCATE_ATTEMPT.get(key)
            if last is not None and now - last < min_interval:
                return False
            _LAST_TRUNCATE_ATTEMPT[key] = now
            _LAST_TRUNCATE_ATTEMPT.move_to_end(key)
            while len(_LAST_TRUNCATE_ATTEMPT) > MAX_SCHEMA_ENTRIES:
                _LAST_TRUNCATE_ATTEMPT.popitem(last=False)

        parent = os.lstat(target.parent)
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid():
            return False
        if not _safe_sidecars(target) or not is_wal_header(target):
            return False

        conn = sqlite3.connect(target.absolute().as_uri() + '?mode=rw', uri=True, timeout=0.25, isolation_level=None)
        conn.execute('PRAGMA busy_timeout=250')
        if target.name == DB_FILENAME:
            from tatai.storage.db import read_schema_version

            if read_schema_version(conn) > SCHEMA_VERSION:
                return False
        harden_db_permissions(target)
        conn.execute(f'PRAGMA journal_size_limit={JOURNAL_SIZE_LIMIT_BYTES}')
        # SQLite reports (0, -1, -1) if there is no WAL to checkpoint.
        return conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone() == (0, 0, 0)
    except (sqlite3.Error, OSError):
        return False
    finally:
        _close_quietly(conn)


def ensure_wal_keeper(path, *, harden_permissions=True):
    """Ensure an idle read-only keeper connection holds the WAL/SHM mapping for ``path``.

    Never creates a missing database, refuses symlinks / foreign-owned files, skips
    non-WAL databases, and fails closed (returning ``False``) on any SQLite/OS error.
    """
    target = Path(path)
    checked = _regular_owned_identity(target)
    key = _resolve_key(target)
    if checked is None:
        with _LOCK:
            stale = _KEEPERS.pop(key, None)
        if stale is not None:
            _close_quietly(stale[1])
        return False

    identity, info = checked
    if info.st_size < 100:
        return False

    stale_to_close = None
    with _LOCK:
        existing = _KEEPERS.get(key)
        if existing is not None:
            if existing[0] == identity:
                _KEEPERS.move_to_end(key)
                return True
            stale_to_close = _KEEPERS.pop(key)[1]
    if stale_to_close is not None:
        _close_quietly(stale_to_close)

    if not is_wal_header(target) or not _safe_sidecars(target):
        return False

    conn = None
    try:
        conn = sqlite3.connect(str(target), timeout=3.0, isolation_level=None, check_same_thread=False)
        conn.execute('PRAGMA busy_timeout=3000')
        conn.execute('PRAGMA query_only=ON')
        # Reading sqlite_master attaches the WAL/SHM mapping; autocommit ends the read tx immediately.
        conn.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchall()
        if conn.in_transaction:
            conn.execute('ROLLBACK')
    except (sqlite3.Error, OSError):
        _close_quietly(conn)
        return False

    if harden_permissions:
        harden_db_permissions(target)

    evicted = []
    with _LOCK:
        # Re-check inode in case the file was replaced concurrently.
        recheck = _regular_owned_identity(target)
        if recheck is None or recheck[0] != identity:
            evicted.append(conn)
        else:
            prev = _KEEPERS.get(key)
            if prev is not None and prev[0] == identity:
                # Another thread raced and installed a keeper first; keep theirs.
                _KEEPERS.move_to_end(key)
                evicted.append(conn)
            else:
                if prev is not None:
                    evicted.append(prev[1])
                _KEEPERS[key] = (identity, conn)
                _KEEPERS.move_to_end(key)
                sidecars = {}
                for suffix in ('-wal', '-shm'):
                    if checked_sidecar := _regular_owned_identity(str(target) + suffix):
                        sidecars[suffix] = checked_sidecar[0]
                _WAL_ORIGINS[key] = (identity, sidecars)
                _WAL_ORIGINS.move_to_end(key)
                while len(_WAL_ORIGINS) > MAX_SCHEMA_ENTRIES:
                    _WAL_ORIGINS.popitem(last=False)
                while len(_KEEPERS) > MAX_KEEPERS:
                    _, (_, old_conn) = _KEEPERS.popitem(last=False)
                    evicted.append(old_conn)
    for item in evicted:
        _close_quietly(item)
    return True


def discard_stale_wal_keeper(path):
    """Detach leftover sidecars known to belong to a replaced database inode."""
    target = Path(path)
    key = _resolve_key(path)
    with _LOCK:
        checked = _regular_owned_identity(target)
        origin = _WAL_ORIGINS.get(key)
        if origin is None or checked is not None and origin[0] == checked[0]:
            return
        if keeper := _KEEPERS.pop(key, None):
            _close_quietly(keeper[1])
        # SQLite does not checkpoint a moved DB. Keep its orphaned sidecars
        # for recovery, but never let the new inode replay those WAL pages.
        archive = f'.{target.name}.replaced-{origin[0][0]}-{origin[0][1]}-{time.time_ns()}'
        for suffix, identity in origin[1].items():
            sidecar = Path(str(target) + suffix)
            current = _regular_owned_identity(sidecar)
            if current is not None and current[0] == identity:
                sidecar.replace(target.with_name(archive + suffix))
        _WAL_ORIGINS.pop(key, None)


def close_wal_keeper(path=None):
    """Close keeper connection(s) and drop schema-init markers for ``path`` (file, dir, or all)."""
    close_pooled_connections(path)
    to_close = []
    with _LOCK:
        if path is None:
            to_close = [entry[1] for entry in _KEEPERS.values()]
            _KEEPERS.clear()
            _SCHEMA_READY.clear()
            _LAST_TRUNCATE_ATTEMPT.clear()
            _WAL_ORIGINS.clear()
        else:
            target_key = _resolve_key(path)
            prefix = target_key.rstrip(os.sep) + os.sep
            for k in list(_KEEPERS):
                if k == target_key or k.startswith(prefix):
                    to_close.append(_KEEPERS.pop(k)[1])
            for sk in list(_SCHEMA_READY):
                if sk[1] == target_key or sk[1].startswith(prefix):
                    _SCHEMA_READY.pop(sk, None)
            for k in list(_LAST_TRUNCATE_ATTEMPT):
                if k == target_key or k.startswith(prefix):
                    _LAST_TRUNCATE_ATTEMPT.pop(k, None)
            for k in list(_WAL_ORIGINS):
                if k == target_key or k.startswith(prefix):
                    _WAL_ORIGINS.pop(k, None)
    for conn in to_close:
        _close_quietly(conn)


def _schema_cookie(conn):
    if conn is None:
        return None
    try:
        row = conn.execute('PRAGMA schema_version').fetchone()
        return int(row[0]) if row is not None and row[0] is not None else None
    except sqlite3.Error:
        return None


def is_schema_initialized(namespace, path, *, conn=None):
    """Check the cached inode, also verifying the live schema cookie if a connection is supplied."""
    checked = _regular_owned_identity(path)
    if checked is None:
        return False
    cookie = _schema_cookie(conn)
    cache_key = (namespace, _resolve_key(path))
    with _LOCK:
        recorded = _SCHEMA_READY.get(cache_key)
        if recorded is not None and recorded[:2] == checked[0] and (conn is None or recorded[2] == cookie):
            _SCHEMA_READY.move_to_end(cache_key)
            return True
    return False


def mark_schema_initialized(namespace, path, *, conn=None):
    """Record that ``namespace`` schema initialization completed for this exact DB inode & schema cookie."""
    checked = _regular_owned_identity(path)
    if checked is None:
        return False
    identity = (*checked[0], _schema_cookie(conn))
    cache_key = (namespace, _resolve_key(path))
    with _LOCK:
        _SCHEMA_READY[cache_key] = identity
        _SCHEMA_READY.move_to_end(cache_key)
        while len(_SCHEMA_READY) > MAX_SCHEMA_ENTRIES:
            _SCHEMA_READY.popitem(last=False)
    return True


def active_keeper_paths():
    """Return tuple of currently held keeper DB paths (diagnostics/tests)."""
    with _LOCK:
        return tuple(_KEEPERS.keys())


atexit.register(close_wal_keeper)
