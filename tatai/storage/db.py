"""Low-level SQLite connection handling, safety guards, schema migration runner, and atomic I/O."""
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import threading
import time

from tatai import paths
from tatai.storage.errors import UnsafeStoragePathError, UnsupportedSchemaVersionError
from tatai.storage.schema import DB_FILENAME, MIGRATIONS, SCHEMA_VERSION
from tatai.storage.wal_keeper import (
    close_wal_keeper,
    ensure_wal_keeper,
    is_schema_initialized,
    mark_schema_initialized,
)

BUSY_TIMEOUT_MS = 5000

_INIT_LOCKS_GUARD = threading.Lock()
_INIT_LOCKS = {}


def _dir_lock(data_dir):
    key = str(Path(data_dir))
    with _INIT_LOCKS_GUARD:
        lock = _INIT_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _INIT_LOCKS[key] = lock
        return lock


def resolve_data_dir(data_dir=None):
    """Return the active data directory, dynamically reading ``paths.DATA_DIR`` when omitted."""
    return Path(data_dir) if data_dir is not None else Path(paths.DATA_DIR)


def resolve_patched_data_dir(current_path, initial_path, fallback_dir):
    """Resolve ``data_dir`` honoring both per-file test patches and ``DATA_DIR`` patches.

    When a test patches only a specific file constant (e.g. ``paths.ARCHIVED_FILE`` or
    ``feishu_bridge.STATE_PATH``), ``current_path != initial_path`` directs storage to
    ``current_path.parent``. Otherwise ``fallback_dir`` (typically ``paths.DATA_DIR``) is used.
    """
    cur = Path(current_path)
    init = Path(initial_path)
    if cur != init:
        return cur.parent
    return Path(fallback_dir)


def db_path(data_dir=None):
    """Path to `<data_dir>/board-state.sqlite3`."""
    return resolve_data_dir(data_dir) / DB_FILENAME


def db_exists(data_dir=None):
    """True when `<data_dir>/board-state.sqlite3` exists (without following symlinks)."""
    target = db_path(data_dir)
    try:
        info = os.lstat(str(target))
    except FileNotFoundError:
        return False
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        raise UnsafeStoragePathError('refusing symlinked database file', target)
    return stat.S_ISREG(info.st_mode)


def _check_safe_directory(directory, *, create=False):
    directory = Path(directory)
    try:
        info = os.lstat(str(directory))
    except FileNotFoundError:
        if not create:
            return False
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = os.lstat(str(directory))
    if stat.S_ISLNK(info.st_mode):
        raise UnsafeStoragePathError('refusing symlinked data directory', directory)
    if not stat.S_ISDIR(info.st_mode):
        raise UnsafeStoragePathError('data directory path is not a directory', directory)
    if info.st_uid != os.getuid():
        raise UnsafeStoragePathError('data directory is owned by another user', directory)
    return True


def _check_safe_file(path, *, allow_missing=True):
    path = Path(path)
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        if allow_missing:
            return None
        raise
    if stat.S_ISLNK(info.st_mode):
        raise UnsafeStoragePathError('refusing symlinked storage file', path)
    if not stat.S_ISREG(info.st_mode):
        raise UnsafeStoragePathError('refusing non-regular storage file', path)
    if info.st_uid != os.getuid():
        raise UnsafeStoragePathError('storage file is owned by another user', path)
    return info


def _check_db_and_sidecars(target):
    _check_safe_file(target, allow_missing=True)
    for suffix in ('-wal', '-shm', '-journal'):
        _check_safe_file(Path(str(target) + suffix), allow_missing=True)


def _harden_db_permissions(target):
    for candidate in (target, Path(str(target) + '-wal'), Path(str(target) + '-shm')):
        try:
            info = os.lstat(str(candidate))
            if stat.S_ISREG(info.st_mode) and (info.st_mode & 0o077):
                os.chmod(str(candidate), 0o600)
        except OSError:
            continue


def read_schema_version(conn):
    """Return the highest schema version recorded in `PRAGMA user_version` or `schema_migrations`."""
    user_ver = int(conn.execute('PRAGMA user_version').fetchone()[0] or 0)
    table_ver = 0
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
    ).fetchone()
    if row is not None:
        max_row = conn.execute('SELECT MAX(version) FROM schema_migrations').fetchone()
        if max_row is not None and max_row[0] is not None:
            table_ver = int(max_row[0])
    return max(user_ver, table_ver)


def _apply_schema(conn, target_path):
    """Verify schema version compatibility and apply pending forward migrations."""
    current_ver = read_schema_version(conn)
    if current_ver > SCHEMA_VERSION:
        raise UnsupportedSchemaVersionError(current_ver, SCHEMA_VERSION, target_path)

    expected = {version for version, _, _ in MIGRATIONS}
    if current_ver == SCHEMA_VERSION and expected <= _applied_migrations(conn):
        return current_ver

    conn.execute('BEGIN IMMEDIATE')
    try:
        current_ver = read_schema_version(conn)
        if current_ver > SCHEMA_VERSION:
            conn.execute('ROLLBACK')
            raise UnsupportedSchemaVersionError(current_ver, SCHEMA_VERSION, target_path)
        applied = _applied_migrations(conn)
        now = time.time()
        for version, name, ddl in MIGRATIONS:
            if version not in applied:
                for statement in _split_sql(ddl):
                    conn.execute(statement)
                conn.execute(
                    'INSERT OR IGNORE INTO schema_migrations(version, name, applied_at) VALUES(?, ?, ?)',
                    (version, name, now),
                )
        conn.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
        conn.execute('COMMIT')
    except BaseException:
        if conn.in_transaction:
            try:
                conn.execute('ROLLBACK')
            except sqlite3.Error:
                pass
        raise
    return SCHEMA_VERSION


def _applied_migrations(conn):
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
    ).fetchone() is None:
        return set()
    return {row[0] for row in conn.execute('SELECT version FROM schema_migrations')}


def _split_sql(ddl):
    """Split a DDL script into individual executable statements without ending an active transaction."""
    statements = []
    buff = []
    for line in ddl.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('--'):
            continue
        buff.append(line)
        if stripped.endswith(';'):
            statements.append('\n'.join(buff))
            buff = []
    if buff:
        tail = '\n'.join(buff).strip()
        if tail:
            statements.append(tail)
    return statements


def connect(data_dir=None, *, readonly=False):
    """Open `<data_dir>/board-state.sqlite3` with WAL, busy_timeout, 0600 mode, and schema check.

    When ``readonly=True``, fails with ``FileNotFoundError`` if the database does not exist,
    opens with ``PRAGMA query_only=ON``, and still refuses unknown future schema versions.
    """
    base = resolve_data_dir(data_dir)
    target = base / DB_FILENAME
    if readonly:
        if not _check_safe_directory(base, create=False):
            raise FileNotFoundError(target)
        info = _check_safe_file(target, allow_missing=True)
        if info is None:
            raise FileNotFoundError(target)
        _check_db_and_sidecars(target)
        conn = sqlite3.connect(str(target), timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f'PRAGMA busy_timeout={BUSY_TIMEOUT_MS}')
            conn.execute('PRAGMA query_only=ON')
            ver = read_schema_version(conn)
            if ver > SCHEMA_VERSION:
                raise UnsupportedSchemaVersionError(ver, SCHEMA_VERSION, target)
            ensure_wal_keeper(target, harden_permissions=True)
        except BaseException:
            conn.close()
            raise
        return conn

    with _dir_lock(base):
        _check_safe_directory(base, create=True)
        _check_db_and_sidecars(target)
        existed = target.exists()
        if not existed:
            # Pre-create the empty regular file with 0600 permissions before sqlite3 opens it.
            flags = (
                os.O_RDWR
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, 'O_NOFOLLOW', 0)
                | getattr(os, 'O_CLOEXEC', 0)
            )
            try:
                fd = os.open(str(target), flags, 0o600)
                try:
                    os.fchmod(fd, 0o600)
                finally:
                    os.close(fd)
            except FileExistsError:
                _check_safe_file(target, allow_missing=False)
        conn = sqlite3.connect(str(target), timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f'PRAGMA busy_timeout={BUSY_TIMEOUT_MS}')
            # Inspect schema version BEFORE setting WAL or touching schema so a newer DB
            # is never altered in any way.
            ver = read_schema_version(conn)
            if ver > SCHEMA_VERSION:
                raise UnsupportedSchemaVersionError(ver, SCHEMA_VERSION, target)
            if ver == SCHEMA_VERSION and is_schema_initialized('board_state', target, conn=conn):
                conn.execute('PRAGMA synchronous=NORMAL')
                conn.execute('PRAGMA foreign_keys=ON')
                _harden_db_permissions(target)
                ensure_wal_keeper(target, harden_permissions=True)
            else:
                conn.execute('PRAGMA journal_mode=WAL')
                conn.execute('PRAGMA synchronous=NORMAL')
                conn.execute('PRAGMA foreign_keys=ON')
                _apply_schema(conn, target)
                _harden_db_permissions(target)
                mark_schema_initialized('board_state', target, conn=conn)
                ensure_wal_keeper(target, harden_permissions=True)
        except BaseException:
            conn.close()
            raise
        return conn


@contextmanager
def open_db(data_dir=None, *, readonly=False):
    """Context manager wrapping :func:`connect`."""
    conn = connect(data_dir, readonly=readonly)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write_transaction(conn):
    """Execute statements inside a single ``BEGIN IMMEDIATE`` transaction."""
    conn.execute('BEGIN IMMEDIATE')
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            try:
                conn.execute('ROLLBACK')
            except sqlite3.Error:
                pass
        raise
    else:
        if conn.in_transaction:
            conn.execute('COMMIT')


def read_regular_bytes(path, *, limit=32 * 1024 * 1024):
    """Read a regular file without following symlinks. Returns ``(bytes, stat_result)`` or ``None``."""
    target = Path(path)
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(str(target), flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise UnsafeStoragePathError('refusing symlinked state file', target) from None
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise UnsafeStoragePathError('refusing non-regular state file', target)
        if info.st_size > limit:
            raise UnsafeStoragePathError('state file exceeds size limit', target)
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b''.join(chunks), info
    finally:
        os.close(fd)


def write_bytes_atomic(path, data, mode=0o600):
    """Atomically write ``data`` to ``path`` with 0600 permissions, refusing symlink targets."""
    target = Path(path)
    _check_safe_directory(target.parent, create=True)
    _check_safe_file(target, allow_missing=True)
    temporary = target.with_name(f'.{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp')
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, 'O_NOFOLLOW', 0)
        | getattr(os, 'O_CLOEXEC', 0)
    )
    fd = os.open(str(temporary), flags, mode)
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise
    finally:
        os.close(fd)
    os.replace(str(temporary), str(target))
    try:
        dir_fd = os.open(str(target.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass
    return target


def write_json_atomic(path, value, *, sort_keys=False, indent=None, trailing_newline=False):
    """Atomically serialize ``value`` as UTF-8 JSON with 0600 permissions."""
    text = json.dumps(value, ensure_ascii=False, sort_keys=sort_keys, indent=indent, allow_nan=False)
    if trailing_newline:
        text += '\n'
    return write_bytes_atomic(path, text.encode('utf-8'), mode=0o600)
