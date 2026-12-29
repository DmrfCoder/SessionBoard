"""Low-level SQLite connection handling, safety guards, schema migration runner, and atomic I/O."""
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
import errno
import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import threading
import time
from weakref import WeakValueDictionary

from tatai import paths
from tatai.storage import conn_pool
from tatai.storage.conn_pool import (
    acquire_connection,
    close_pooled_connections,
    disable_checkpoint_on_close,
    has_open_handles,
)
from tatai.storage.errors import UnsafeStoragePathError, UnsupportedSchemaVersionError
from tatai.storage.schema import DB_FILENAME, MIGRATIONS, SCHEMA_VERSION, OBSERVED_DOMAIN_TRIGGERS, WORKTREE_SORT_INDEXES
from tatai.storage.wal_keeper import (
    JOURNAL_SIZE_LIMIT_BYTES,
    close_wal_keeper,
    db_and_wal_signature,
    discard_stale_wal_keeper,
    ensure_wal_keeper,
    has_active_keeper,
    is_schema_initialized,
    is_wal_database,
    is_wal_header,
    mark_schema_initialized,
)

BUSY_TIMEOUT_MS = 5000
logger = logging.getLogger(__name__)
_CORRUPTION_CODES = {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}

_INIT_LOCKS_GUARD = threading.Lock()
_INIT_LOCKS = {}
_OPEN_DB_PATHS = {}
_WORKTREE_SIGNATURE_LOCK = threading.Lock()
_DB_WRITE_LOCKS = WeakValueDictionary()
_NON_DOMAIN_COMMITS = {'worktree': OrderedDict(), 'observed': OrderedDict()}
_NON_WORKTREE_COMMITS = _NON_DOMAIN_COMMITS['worktree']
_MAX_SIGNATURE_PATHS = 64


class _OutdatedSchemaVersionError(Exception):
    """A read requires an upgrade before querying the current schema."""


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


def _check_db_and_sidecars(target, *, include_main=True):
    if include_main:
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


def _apply_schema(conn, target_path, current_ver):
    """Verify schema version compatibility and apply pending forward migrations."""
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


class _BoardConnection(sqlite3.Connection):
    """Store the data version at which this connection last checked the schema."""


def _validate_schema(conn, target, *, require_current_schema=False):
    ver = read_schema_version(conn)
    if ver > SCHEMA_VERSION:
        raise UnsupportedSchemaVersionError(ver, SCHEMA_VERSION, target)
    if require_current_schema and ver < SCHEMA_VERSION:
        raise _OutdatedSchemaVersionError(ver)
    return ver


def _reuse_board_connection(conn, target, *, readonly, require_current_schema):
    data_version = conn.execute('PRAGMA data_version').fetchone()[0]
    if conn.checked_data_version != data_version:
        ver = _validate_schema(conn, target, require_current_schema=require_current_schema)
        if not readonly and (ver != SCHEMA_VERSION
                             or not is_schema_initialized('board_state', target, conn=conn)):
            return False
        conn.checked_data_version = data_version
    return True


def _new_board_connection(uri):
    conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000.0,
                           isolation_level=None, check_same_thread=False, factory=_BoardConnection)
    conn.row_factory = sqlite3.Row
    return conn


def connect(data_dir=None, *, readonly=False, require_current_schema=False):
    """Borrow a checked board-state connection, returned to the pool by close()."""
    base = resolve_data_dir(data_dir)
    target = base / DB_FILENAME
    exists = _check_safe_directory(base, create=False)
    info = _check_safe_file(target, allow_missing=True) if exists else None
    if readonly and info is None:
        close_pooled_connections(target)
        raise FileNotFoundError(target)
    _check_db_and_sidecars(target, include_main=False)

    if readonly:
        def open_fn():
            discard_stale_wal_keeper(target)
            # mode=rw preserves WAL read support while refusing to create a
            # replacement file if the DB disappears between validation and open.
            conn = _new_board_connection(target.absolute().as_uri() + '?mode=rw')
            try:
                conn.execute('PRAGMA query_only=ON')
                data_version = conn.execute('PRAGMA data_version').fetchone()[0]
                _validate_schema(conn, target, require_current_schema=require_current_schema)
                conn.checked_data_version = data_version
                ensure_wal_keeper(target, harden_permissions=True)
            except BaseException:
                conn.close()
                raise
            return conn
    else:
        def open_fn():
            discard_stale_wal_keeper(target)
            if is_schema_initialized('board_state', target):
                conn = _connect_writable(target, initialized_only=True)
                if conn is not None:
                    return conn

            with _dir_lock(base):
                _check_safe_directory(base, create=True)
                _check_db_and_sidecars(target)
                if not target.exists():
                    flags = (os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
                             | getattr(os, 'O_CLOEXEC', 0))
                    try:
                        fd = os.open(str(target), flags, 0o600)
                        try:
                            os.fchmod(fd, 0o600)
                        finally:
                            os.close(fd)
                    except FileExistsError:
                        _check_safe_file(target, allow_missing=False)
                return _connect_writable(target)

    return acquire_connection(
        target, readonly=readonly, mode_tag='board-current' if readonly and require_current_schema else 'board',
        open_fn=open_fn, validate=lambda conn: _reuse_board_connection(
            conn, target, readonly=readonly, require_current_schema=readonly and require_current_schema,
        ),
    )


def _connect_writable(target, *, initialized_only=False):
    # Probe the WAL header only while this process holds zero SQLite handles on target,
    # avoiding POSIX close()-induced fcntl lock cancellation on an active database.
    cold_wal_hint = (
        not initialized_only
        and not has_open_handles(target)
        and not has_active_keeper(target)
        and is_wal_header(target)
    )
    conn = _new_board_connection(target.absolute().as_uri() + '?mode=rw')
    try:
        data_version = conn.execute('PRAGMA data_version').fetchone()[0]
        ver = _validate_schema(conn, target)
        initialized = ver == SCHEMA_VERSION and is_schema_initialized('board_state', target, conn=conn)
        if not initialized:
            if initialized_only:
                conn.close()
                return None
            if not cold_wal_hint and not is_wal_database(target, conn=conn):
                conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA synchronous=NORMAL')
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute(f'PRAGMA journal_size_limit={JOURNAL_SIZE_LIMIT_BYTES}')
        if not initialized:
            _apply_schema(conn, target, ver)
            for ddl in OBSERVED_DOMAIN_TRIGGERS:
                conn.execute(ddl)
            for ddl in WORKTREE_SORT_INDEXES:
                conn.execute(ddl)
            mark_schema_initialized('board_state', target, conn=conn)
        _harden_db_permissions(target)
        ensure_wal_keeper(target, harden_permissions=True, assume_wal=True)
        conn.checked_data_version = data_version
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def open_db(data_dir=None, *, readonly=False, require_current_schema=False):
    """Context manager wrapping :func:`connect`."""
    base = resolve_data_dir(data_dir)
    conn = connect(base, readonly=readonly, require_current_schema=require_current_schema)
    try:
        if not readonly:
            _OPEN_DB_PATHS[id(conn)] = base / DB_FILENAME
        yield conn
    finally:
        _OPEN_DB_PATHS.pop(id(conn), None)
        conn.close()


def _transaction_db_path(conn):
    target = _OPEN_DB_PATHS.get(id(conn))
    if target is not None:
        return target
    # Callers of bare connect() own close(), so their connections are never registered.
    cursor = conn.execute('PRAGMA database_list')
    cursor.row_factory = None
    for _, schema, filename in cursor:
        if schema == 'main' and Path(filename).name == DB_FILENAME:
            return Path(filename)
    return None


def _effective_domain_db_signature(data_dir, domain):
    target = Path(conn_pool._pool_path(db_path(data_dir)))
    raw = db_and_wal_signature(target)
    with _WORKTREE_SIGNATURE_LOCK:
        terminal, anchor = _NON_DOMAIN_COMMITS[domain].get(target, (None, None))
        return anchor if terminal == raw else raw


def effective_worktree_db_signature(data_dir):
    """Fingerprint excluding known local commits outside the Worktree domain."""
    return _effective_domain_db_signature(data_dir, 'worktree')


def effective_observed_db_signature(data_dir):
    """Fingerprint excluding known local commits outside observed_sessions."""
    return _effective_domain_db_signature(data_dir, 'observed')


def _db_write_lock(target):
    # Keep local commits ordered through fingerprint publication. SQLite still
    # coordinates with external writers, and connection opening stays parallel.
    with _WORKTREE_SIGNATURE_LOCK:
        lock = _DB_WRITE_LOCKS.get(target)
        if lock is None:
            lock = threading.RLock()
            _DB_WRITE_LOCKS[target] = lock
        return lock


def _record_non_domain_commit(conn, target, before_sig, before_version, *, domains):
    # COMMIT releases SQLite's writer lock before Python can sample the files. Take
    # it back without waiting, and verify that another connection did not commit
    # in the gap. Including another writer's fingerprint could hide Worktree changes.
    timeout = conn.execute('PRAGMA busy_timeout').fetchone()[0]
    conn.execute('PRAGMA busy_timeout=0')
    try:
        conn.execute('BEGIN IMMEDIATE')
        try:
            if conn.execute('PRAGMA data_version').fetchone()[0] != before_version:
                return
            after_sig = db_and_wal_signature(target)
            before_db, after_db = before_sig[0], after_sig[0]
            # data_version refers to the open inode. A replacement at the same path
            # can change the file fingerprint without changing data_version.
            if (after_sig == before_sig or before_db is None or after_db is None
                    or before_db[:2] != after_db[:2]):
                return
            with _WORKTREE_SIGNATURE_LOCK:
                for domain in domains:
                    commits = _NON_DOMAIN_COMMITS[domain]
                    terminal, anchor = commits.get(target, (None, None))
                    commits[target] = (after_sig, anchor if terminal == before_sig else before_sig)
                    commits.move_to_end(target)
                    while len(commits) > _MAX_SIGNATURE_PATHS:
                        commits.popitem(last=False)

        finally:
            conn.execute('ROLLBACK')
    finally:
        conn.execute(f'PRAGMA busy_timeout={timeout}')


def _record_non_worktree_commit(conn, target, before_sig, before_version):
    # Keep the historical four-argument instrumentation hook for other-domain writes.
    return _record_non_domain_commit(conn, target, before_sig, before_version,
                                     domains=('worktree', 'observed'))


@contextmanager
def write_transaction(conn, *, db_path=None, domain='other'):
    """Execute statements atomically and track committed board-state writes by domain."""
    target = Path(db_path) if db_path is not None else _transaction_db_path(conn)
    if target is not None:
        target = target.resolve()
    with _db_write_lock(target) if target is not None else nullcontext():
        conn.execute('BEGIN IMMEDIATE')
        try:
            changes_before = conn.total_changes
            if target is not None:
                version_before = conn.execute('PRAGMA data_version').fetchone()[0]
                signature_before = db_and_wal_signature(target)
            yield conn
            if not conn.in_transaction:
                return
            conn.execute('COMMIT')
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute('ROLLBACK')
                except sqlite3.Error:
                    pass
            raise
        if target is None or conn.total_changes == changes_before:
            return
        with _WORKTREE_SIGNATURE_LOCK:
            if domain in _NON_DOMAIN_COMMITS:
                _NON_DOMAIN_COMMITS[domain].pop(target, None)
        domains = tuple(name for name in _NON_DOMAIN_COMMITS if name != domain)
        try:
            if domain not in _NON_DOMAIN_COMMITS:
                _record_non_worktree_commit(conn, target, signature_before, version_before)
            else:
                _record_non_domain_commit(conn, target, signature_before, version_before, domains=domains)
        except sqlite3.Error:
            # The write committed; missing anchors safely expose the raw signature.
            pass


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


def observed_domain_revision(data_dir):
    """Read the observed table's cross-process generation without acquiring a writer."""
    if not db_path(data_dir).exists():
        return None
    with open_db(data_dir, readonly=True) as conn:
        row = conn.execute("SELECT value_json FROM runtime_kv WHERE key='__observed_rev__'").fetchone()
        if row:
            return int(row[0])
        # Until the first observed write, the triggers are the only indication
        # that this database can provide a trustworthy domain revision.
        installed = conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='trigger' AND "
            "name IN ('observed_domain_insert', 'observed_domain_update', 'observed_domain_delete')",
        ).fetchone()[0]
        return 0 if installed == len(OBSERVED_DOMAIN_TRIGGERS) else None


def _is_corruption_error(exc):
    code = getattr(exc, 'sqlite_errorcode', 0)
    if (code & 0xff) in _CORRUPTION_CODES:
        return True
    msg = str(exc).lower()
    return 'file is not a database' in msg or 'database disk image is malformed' in msg


def ensure_healthy_db(data_dir=None):
    """Verify `<data_dir>/board-state.sqlite3` on startup; quarantine and recreate if corrupt.

    Never touches missing databases, never downgrades/quarantines newer schema versions,
    and re-raises transient lock/permission errors rather than quarantining healthy files.
    """
    base = resolve_data_dir(data_dir)
    target = base / DB_FILENAME
    exists = _check_safe_directory(base, create=False)
    info = _check_safe_file(target, allow_missing=True) if exists else None
    if info is None:
        return {'status': 'missing'}
    _check_db_and_sidecars(target, include_main=False)

    corrupt_reason = None
    if info.st_size > 0 and not has_open_handles(target) and not has_active_keeper(target):
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
        fd = os.open(str(target), flags)
        try:
            magic = os.pread(fd, 16, 0)
        finally:
            os.close(fd)
        if magic != b'SQLite format 3\x00':
            corrupt_reason = 'file is not a database (invalid header)'

    conn = None
    if corrupt_reason is None:
        try:
            conn = sqlite3.connect(
                target.absolute().as_uri() + '?mode=rw',
                uri=True,
                timeout=BUSY_TIMEOUT_MS / 1000.0,
                isolation_level=None,
            )
            disable_checkpoint_on_close(conn)
            conn.execute('PRAGMA query_only=ON')
            row = conn.execute('PRAGMA quick_check(1)').fetchone()
            if row is None or str(row[0]).lower() != 'ok':
                corrupt_reason = f'quick_check failed: {row[0] if row else None}'
            else:
                ver = read_schema_version(conn)
                if ver > SCHEMA_VERSION:
                    raise UnsupportedSchemaVersionError(ver, SCHEMA_VERSION, target)
        except UnsupportedSchemaVersionError:
            raise
        except sqlite3.DatabaseError as exc:
            if not _is_corruption_error(exc):
                raise
            corrupt_reason = str(exc)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    if corrupt_reason is None:
        return {'status': 'ok'}

    with _dir_lock(base):
        close_wal_keeper(target)
        stamp = time.strftime('%Y%m%d-%H%M%S', time.localtime())
        backup = target.with_name(f'{target.name}.corrupt-{stamp}.bak')
        if backup.exists():
            backup = target.with_name(f'{target.name}.corrupt-{stamp}-{secrets.token_hex(3)}.bak')
        target.replace(backup)
        for suffix in ('-wal', '-shm', '-journal'):
            sidecar = Path(str(target) + suffix)
            if sidecar.exists():
                try:
                    sidecar.replace(Path(str(backup) + suffix))
                except OSError:
                    pass
        with open_db(base, readonly=False):
            pass
    logger.error(
        'Corrupt %s quarantined to %s (%s); recreated clean database',
        target.name,
        backup,
        corrupt_reason,
    )
    return {'status': 'recovered', 'backup': str(backup), 'reason': corrupt_reason}
