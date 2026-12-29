"""Process-wide SQLite leases with bounded idle connections and explicit shutdown."""
import atexit
from collections import OrderedDict
from functools import lru_cache
import logging
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time
from weakref import ref, WeakSet

logger = logging.getLogger(__name__)
_NO_CKPT_ON_CLOSE = getattr(sqlite3, 'SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE', None)
_WAL_CHECK_STALE_HOOK = None
_WAL_RECOVER_HOOK = None

MAX_IDLE_PER_KEY = 12
IDLE_TTL_SECONDS = 90.0
MAX_TOTAL_IDLE_CONNECTIONS = 48
READONLY_CACHE_SIZE_KIB = -512
READWRITE_CACHE_SIZE_KIB = -2000
SHRINK_INTERVAL_S = 30.0
_EVICTED_TTL = 0
_EVICTED_CAP = 0
_LOCK = threading.RLock()
# Both indexes are ordered by return time. Only idle entries appear in them.
_IDLE = OrderedDict()
_IDLE_BY_KEY = {}
_LEASED = set()
_OPENING = set()
_CLOSING = set()
_FATAL_ERRORS = {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_IOERR,
                 sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_INTERNAL, sqlite3.SQLITE_PROTOCOL}
_SCHEMA_ACTIONS = {
    sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_DROP_TABLE,
    sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_CREATE_TRIGGER,
    sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_CREATE_VIEW, sqlite3.SQLITE_DROP_VIEW,
    sqlite3.SQLITE_CREATE_VTABLE, sqlite3.SQLITE_DROP_VTABLE, sqlite3.SQLITE_REINDEX,
}
_CONNECTION_PRAGMAS = {
    'cache_size', 'defer_foreign_keys', 'foreign_keys', 'ignore_check_constraints',
    'journal_mode', 'journal_size_limit', 'legacy_alter_table', 'locking_mode',
    'mmap_size', 'query_only', 'read_uncommitted', 'recursive_triggers', 'synchronous',
    'temp_store', 'trusted_schema', 'user_version', 'wal_autocheckpoint',
}


def _close(conn):
    try:
        conn.close()
    except sqlite3.Error:
        pass


def disable_checkpoint_on_close(conn):
    """Best-effort guard so read-only / transient handles never checkpoint or unlink WAL on close."""
    if _NO_CKPT_ON_CLOSE is None or conn is None:
        return False
    setconfig = getattr(conn, 'setconfig', None)
    if not callable(setconfig):
        return False
    try:
        setconfig(_NO_CKPT_ON_CLOSE, True)
        return True
    except (sqlite3.Error, AttributeError, TypeError):
        return False


def is_sqlite_io_error(error):
    """True when ``error`` is a SQLite disk I/O error (``SQLITE_IOERR`` or extended code)."""
    if not isinstance(error, sqlite3.DatabaseError):
        return False
    code = getattr(error, 'sqlite_errorcode', 0) or 0
    if (code & 0xff) == sqlite3.SQLITE_IOERR:
        return True
    return 'disk i/o error' in str(error).lower()


def sqlite_error_details(error):
    """Format extended SQLite error metadata for diagnostics."""
    code = getattr(error, 'sqlite_errorcode', None)
    name = getattr(error, 'sqlite_errorname', None)
    if code is not None or name:
        return f'{name or "SQLITE_ERROR"}({code}): {error}'
    return f'{type(error).__name__}: {error}'


def register_wal_recovery_hooks(*, check_sidecar_stale=None, recover_db=None):
    """Register process-wide WAL sidecar divergence detection and reset callbacks."""
    global _WAL_CHECK_STALE_HOOK, _WAL_RECOVER_HOOK
    _WAL_CHECK_STALE_HOOK = check_sidecar_stale
    _WAL_RECOVER_HOOK = recover_db


def has_open_handles(path):
    """True when any pooled, leased, or closing SQLite handle holds an open FD on ``path``."""
    target = Path(path).absolute()
    canonical = _pool_path(target)
    with _LOCK:
        return any(
            entry.key[0] == canonical
            for entry in (*_IDLE, *_LEASED, *_CLOSING)
        )


def _recover_on_io_error(path, error, *, stage):
    """Flush all idle handles and invoke WAL keeper reset after a SQLite disk I/O error."""
    logger.warning(
        'SQLite disk I/O error on %s during %s (%s); resetting pooled connections and WAL keeper',
        Path(path).name,
        stage,
        sqlite_error_details(error),
    )
    recover = _WAL_RECOVER_HOOK
    if callable(recover):
        try:
            recover(path, reason=f'sqlite_ioerr:{stage}', error=error)
            return
        except Exception:
            logger.debug('WAL recovery hook failed for %s', path, exc_info=True)
    close_pooled_connections(path)


def _identity(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise PermissionError(f'Unsafe SQLite file: {path}')
    return (info.st_dev, info.st_ino)


@lru_cache(maxsize=64)
def _canonical_path(path, directory_generation):
    # The directory generation invalidates a cached resolution after a rename
    # or symlink retarget without walking all path components on every borrow.
    return str(Path(path).resolve())


def _pool_path(target):
    target = target.absolute()
    try:
        parent = target.parent.stat()
    except FileNotFoundError:
        return str(target.resolve())
    generation = (parent.st_dev, parent.st_ino, parent.st_ctime_ns)
    canonical = _canonical_path(str(target), generation)
    if canonical != str(target):
        # A leaf symlink may resolve through another link outside this parent.
        if target.is_symlink():
            return str(target.resolve())
        # Renaming an ancestor does not necessarily update the parent's stat.
        try:
            same_parent = os.path.samestat(parent, Path(canonical).parent.stat())
        except FileNotFoundError:
            same_parent = False
        if not same_parent:
            _canonical_path.cache_clear()
            return _canonical_path(str(target), generation)
    return canonical


class _Entry:
    def __init__(self, key, identity):
        self.key = key
        self.identity = identity
        self.owner = threading.get_ident()
        self.retired = False
        self.last_used_at = 0.0
        self.readonly = bool(key[1])

    def attach(self, identity, conn):
        self.identity = identity
        self.conn = conn
        self.row_factory = conn.row_factory
        self.text_factory = conn.text_factory
        self.busy_timeout = conn.execute('PRAGMA busy_timeout').fetchone()[0]
        self.reset_timeout = False
        cache_size = READONLY_CACHE_SIZE_KIB if self.readonly else READWRITE_CACHE_SIZE_KIB
        conn.execute(f'PRAGMA cache_size={cache_size}').close()
        if self.readonly:
            disable_checkpoint_on_close(conn)
        self.last_shrink_at = time.monotonic()
        conn.set_authorizer(self.authorize)

    def authorize(self, action, arg1, arg2, database, _source):
        if action == sqlite3.SQLITE_PRAGMA and arg2 is not None:
            pragma = arg1.lower()
            if pragma == 'busy_timeout':
                self.reset_timeout = True
            elif pragma in _CONNECTION_PRAGMAS:
                self.retired = True
        elif (action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH)
              or database == 'temp'
              or action in _SCHEMA_ACTIONS
              or (arg1 == 'schema_migrations' and action in (
                  sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
              ))):
            self.retired = True
        return sqlite3.SQLITE_OK


class _LeasedCursor:
    """Keep a cursor and its connection tied to the lease that created it."""

    def __init__(self, lease, cursor):
        self._lease = ref(lease)
        self._cursor = cursor

    def _current_lease(self):
        lease = self._lease()
        if lease is None:
            raise sqlite3.ProgrammingError('Cannot operate on a closed database.')
        lease._current()
        return lease

    @property
    def connection(self):
        return self._current_lease()

    def __getattr__(self, name):
        self._current_lease()
        value = getattr(self._cursor, name)
        if not callable(value) or name == 'row_factory':
            return value

        def invoke(*args, **kwargs):
            lease = self._current_lease()
            try:
                result = getattr(self._cursor, name)(*args, **kwargs)
            except sqlite3.DatabaseError as exc:
                lease._note_error(exc)
                raise
            return self if result is self._cursor else result

        return invoke

    def __setattr__(self, name, value):
        if name.startswith('_'):
            object.__setattr__(self, name, value)
        else:
            self._current_lease()
            setattr(self._cursor, name, value)

    def __iter__(self):
        return self

    def __next__(self):
        lease = self._current_lease()
        try:
            return next(self._cursor)
        except sqlite3.DatabaseError as exc:
            lease._note_error(exc)
            raise


class _PooledConnectionProxy:
    """One lease. Closing it invalidates its cursors before returning the handle."""

    def __init__(self, entry, limit):
        self._entry = entry
        self._limit = limit
        self._owner = threading.get_ident()
        self._owner_thread = threading.current_thread()
        self._cursors = WeakSet()

    def _current(self):
        if self._entry is None:
            raise sqlite3.ProgrammingError('Cannot operate on a closed database.')
        if threading.get_ident() != self._owner or threading.current_thread() is not self._owner_thread:
            raise sqlite3.ProgrammingError('SQLite lease belongs to another thread.')
        return self._entry

    def _note_error(self, error):
        code = getattr(error, 'sqlite_errorcode', 0)
        if (code & 0xff) in _FATAL_ERRORS or is_sqlite_io_error(error):
            self._entry.retired = True
        if is_sqlite_io_error(error):
            _recover_on_io_error(self._entry.key[0], error, stage='query')

    def _call(self, name, *args, **kwargs):
        entry = self._current()
        try:
            result = getattr(entry.conn, name)(*args, **kwargs)
        except sqlite3.DatabaseError as exc:
            self._note_error(exc)
            raise
        if isinstance(result, sqlite3.Cursor):
            self._cursors.add(result)
            return _LeasedCursor(self, result)
        return self if result is entry.conn else result

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        value = getattr(self._current().conn, name)
        if callable(value) and name not in {'row_factory', 'text_factory'}:
            def invoke(*args, **kwargs):
                if name in {'set_authorizer', 'set_progress_handler', 'set_trace_callback', 'create_function',
                            'create_aggregate', 'create_window_function', 'create_collation',
                            'enable_load_extension', 'setlimit', 'setconfig', 'blobopen'}:
                    self._current().retired = True
                return self._call(name, *args, **kwargs)
            return invoke
        return value

    def __setattr__(self, name, value):
        if name.startswith('_'):
            object.__setattr__(self, name, value)
        else:
            entry = self._current()
            if name == 'autocommit':
                entry.retired = True
            setattr(entry.conn, name, value)

    def execute(self, *args, **kwargs):
        return self._call('execute', *args, **kwargs)

    def executemany(self, *args, **kwargs):
        return self._call('executemany', *args, **kwargs)

    def executescript(self, *args, **kwargs):
        return self._call('executescript', *args, **kwargs)

    def cursor(self, *args, **kwargs):
        return self._call('cursor', *args, **kwargs)

    def commit(self):
        return self._call('commit')

    def rollback(self):
        return self._call('rollback')

    def __enter__(self):
        return self._call('__enter__')

    def __exit__(self, exc_type, exc, traceback):
        self._current()
        if isinstance(exc, sqlite3.DatabaseError):
            self._note_error(exc)
        return self._call('__exit__', exc_type, exc, traceback)

    def close(self):
        if self._entry is None:
            return
        entry = self._current()
        self._entry = None
        conn = entry.conn
        try:
            # An unfinished SELECT can retain a WAL read lock even in autocommit.
            for cursor in self._cursors:
                cursor.close()
            if conn.in_transaction:
                conn.rollback()
            conn.isolation_level = None
            conn.row_factory = entry.row_factory
            conn.text_factory = entry.text_factory
            if entry.reset_timeout and not entry.retired:
                if conn.execute('PRAGMA busy_timeout').fetchone()[0] != entry.busy_timeout:
                    conn.execute(f'PRAGMA busy_timeout={entry.busy_timeout}').close()
            if not entry.retired and time.monotonic() - entry.last_shrink_at >= SHRINK_INTERVAL_S:
                try:
                    conn.execute('PRAGMA shrink_memory').close()
                except sqlite3.Error as exc:
                    if (getattr(exc, 'sqlite_errorcode', 0) & 0xff) in _FATAL_ERRORS:
                        entry.retired = True
                entry.last_shrink_at = time.monotonic()
        except sqlite3.Error:
            entry.retired = True
        finally:
            self._cursors.clear()
            self._return(entry)

    def _return(self, entry):
        to_close = []
        with _LOCK:
            _LEASED.discard(entry)
            if entry.retired or not self._limit:
                _CLOSING.add(entry)
                to_close.append(entry)
            else:
                now = entry.last_used_at = time.monotonic()
                bucket = _IDLE_BY_KEY.setdefault(entry.key, OrderedDict())
                bucket[entry] = None
                _IDLE[entry] = None
                while len(bucket) > self._limit:
                    to_close.append(_detach_idle_locked(next(iter(bucket))))
                to_close.extend(_evict_idle_locked(now))
        _close_entries(to_close)

    def __del__(self):
        entry = getattr(self, '_entry', None)
        if entry is not None:
            # A lease abandoned by its caller must never re-enter the idle pool.
            entry.retired = True
            self._entry = None
            self._return(entry)


def _pop_idle_locked(entry):
    del _IDLE[entry]
    bucket = _IDLE_BY_KEY[entry.key]
    del bucket[entry]
    if not bucket:
        del _IDLE_BY_KEY[entry.key]


def _detach_idle_locked(entry):
    _pop_idle_locked(entry)
    entry.retired = True
    _CLOSING.add(entry)
    return entry


def _close_entries(entries):
    for entry in entries:
        try:
            _close(entry.conn)
        finally:
            with _LOCK:
                _CLOSING.discard(entry)


def _evict_idle_locked(now):
    """Detach expired/oldest idle entries; caller closes them outside _LOCK."""
    global _EVICTED_TTL, _EVICTED_CAP
    to_close = []
    while _IDLE:
        entry = next(iter(_IDLE))
        if now - entry.last_used_at < IDLE_TTL_SECONDS:
            break
        to_close.append(_detach_idle_locked(entry))
        _EVICTED_TTL += 1
    while len(_IDLE) > MAX_TOTAL_IDLE_CONNECTIONS:
        to_close.append(_detach_idle_locked(next(iter(_IDLE))))
        _EVICTED_CAP += 1
    return to_close


def acquire_connection(path, *, readonly=False, mode_tag='default', open_fn,
                       max_per_thread=MAX_IDLE_PER_KEY, validate=None):
    """Borrow a handle. open_fn must use autocommit and check_same_thread=False.

    The legacy max_per_thread keyword now caps idle handles in the bucket.
    validate may reject a borrowed idle handle or raise, outside the registry lock.
    """
    target = Path(path).absolute()
    key = (_pool_path(target), bool(readonly), mode_tag)
    limit = max(0, min(MAX_IDLE_PER_KEY, max_per_thread))
    ioerr_retried = False
    while True:
        check_stale = _WAL_CHECK_STALE_HOOK
        if callable(check_stale):
            try:
                stale_info = check_stale(target)
            except Exception:
                stale_info = None
            if stale_info:
                recover = _WAL_RECOVER_HOOK
                if callable(recover):
                    try:
                        recover(target, reason='shm_inode_diverged')
                    except Exception:
                        close_pooled_connections(target)
                else:
                    close_pooled_connections(target)
        opening = False
        try:
            with _LOCK:
                observed = _identity(target)
                # Closing an old handle can still affect the WAL at this path.
                replaced = [entry for entry in _LEASED | _OPENING | _CLOSING
                            if entry.key[0] == key[0] and entry.identity != observed
                            and (entry not in _OPENING or entry.identity is not None)]
                for entry in replaced:
                    entry.retired = True
                stale = [entry for entry in _IDLE if entry.key[0] == key[0]
                         and entry.identity != observed]
                to_close = [_detach_idle_locked(entry) for entry in stale]
                to_close.extend(_evict_idle_locked(time.monotonic()))
                bucket = _IDLE_BY_KEY.get(key)
                entry = None
                if not replaced:
                    if limit and bucket:
                        entry = next(reversed(bucket))
                        _pop_idle_locked(entry)
                        entry.owner = threading.get_ident()
                        _LEASED.add(entry)
                    else:
                        entry = _Entry(key, observed)
                        _OPENING.add(entry)
                        opening = True
        except PermissionError:
            close_pooled_connections(target)
            raise
        _close_entries(to_close)
        if replaced:
            raise sqlite3.OperationalError(f'Replaced SQLite file still has an active lease: {path}')
        if not opening:
            proxy = _PooledConnectionProxy(entry, limit)
            try:
                if validate is None or (validate(entry.conn) and _identity(target) == entry.identity):
                    return proxy
            except BaseException as exc:
                entry.retired = True
                proxy.close()
                if is_sqlite_io_error(exc):
                    _recover_on_io_error(key[0], exc, stage='validate')
                    if not ioerr_retried:
                        ioerr_retried = True
                        continue
                raise
            entry.retired = True
            proxy.close()
            continue

        conn = None
        try:
            conn = open_fn()
            identity = _identity(target)
            if identity is None or observed is not None and observed != identity:
                raise sqlite3.OperationalError(f'SQLite file was replaced while opening: {path}')
            entry.attach(identity, conn)
            with _LOCK:
                if _identity(target) != identity:
                    raise sqlite3.OperationalError(f'SQLite file was replaced while opening: {path}')
                _OPENING.remove(entry)
                _LEASED.add(entry)
        except BaseException as exc:
            with _LOCK:
                _OPENING.discard(entry)
                if conn is not None:
                    entry.conn = conn
                    _CLOSING.add(entry)
            if conn is not None:
                _close_entries((entry,))
            if is_sqlite_io_error(exc):
                _recover_on_io_error(key[0], exc, stage='open')
                if not ioerr_retried:
                    ioerr_retried = True
                    continue
            raise
        return _PooledConnectionProxy(entry, limit)


def close_pooled_connections(path=None):
    """Close matching idle handles and retire matching outstanding leases."""
    if path is not None:
        requested = Path(path)
        targets = {str(requested.resolve()), str(requested.parent.resolve() / requested.name)}
        prefixes = tuple(target.rstrip(os.sep) + os.sep for target in targets)

    def matches(entry):
        return path is None or entry.key[0] in targets or entry.key[0].startswith(prefixes)

    with _LOCK:
        to_close = [_detach_idle_locked(entry) for entry in list(_IDLE) if matches(entry)]
        for entry in _LEASED | _OPENING:
            if matches(entry):
                entry.retired = True
    _close_entries(to_close)


def pool_stats():
    """Return a snapshot of pool occupancy for diagnostics."""
    with _LOCK:
        return {'threads': len({entry.owner for entry in _LEASED | _OPENING}),
                'idle': len(_IDLE), 'leased': len(_LEASED), 'opening': len(_OPENING),
                'max_total_idle': MAX_TOTAL_IDLE_CONNECTIONS, 'idle_ttl_seconds': IDLE_TTL_SECONDS,
                'evicted_ttl': _EVICTED_TTL, 'evicted_cap': _EVICTED_CAP}


atexit.register(close_pooled_connections)
