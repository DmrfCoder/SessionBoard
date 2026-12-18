"""Thread-local SQLite leases with bounded idle connections and explicit shutdown."""
import atexit
from collections import OrderedDict
from functools import lru_cache
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time
from weakref import WeakSet

MAX_CONNECTIONS_PER_THREAD = 6
IDLE_TTL_SECONDS = 90.0
MAX_TOTAL_IDLE_CONNECTIONS = 24
READONLY_CACHE_SIZE_KIB = -512
READWRITE_CACHE_SIZE_KIB = -2000
SHRINK_INTERVAL_S = 30.0
_EVICTED_TTL = 0
_EVICTED_CAP = 0
_LOCAL = threading.local()
_LOCK = threading.RLock()
_POOLS = WeakSet()
_FATAL_ERRORS = {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_IOERR,
                 sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_INTERNAL, sqlite3.SQLITE_PROTOCOL}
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
    try:
        parent = target.parent.stat()
    except FileNotFoundError:
        return str(target.resolve())
    return _canonical_path(str(target), (parent.st_dev, parent.st_ino, parent.st_ctime_ns))


class _ThreadPool:
    def __init__(self):
        self.idle = OrderedDict()
        self.leased = set()
        self.opening = set()
        self.closing = set()

    def __del__(self, _lock=_LOCK, _close_fn=_close):
        # The thread-local reference goes away when its owner thread exits.
        # Detach under _LOCK so concurrent eviction in other threads cannot
        # mutate self.idle while we iterate.
        if _lock is not None:
            with _lock:
                entries = list(self.idle.values())
                self.idle.clear()
        else:
            entries = list(self.idle.values())
            self.idle.clear()
        for entry in entries:
            _close_fn(entry.conn)


class _Entry:
    def __init__(self, key):
        self.key = key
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
              or action in (sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_DROP_TABLE)
              or (arg1 == 'schema_migrations' and action in (
                  sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
              ))):
            self.retired = True
        return sqlite3.SQLITE_OK


class _PooledConnectionProxy:
    """One lease. Closing it invalidates its cursors before returning the handle."""

    def __init__(self, pool, entry, limit):
        self._pool = pool
        self._entry = entry
        self._limit = limit
        self._owner = threading.get_ident()
        self._cursors = WeakSet()

    def _current(self):
        if self._entry is None:
            raise sqlite3.ProgrammingError('Cannot operate on a closed database.')
        if threading.get_ident() != self._owner:
            raise sqlite3.ProgrammingError('SQLite lease belongs to another thread.')
        return self._entry

    def _note_error(self, error):
        code = getattr(error, 'sqlite_errorcode', 0)
        if (code & 0xff) in _FATAL_ERRORS:
            self._entry.retired = True

    def _call(self, name, *args, **kwargs):
        entry = self._current()
        try:
            result = getattr(entry.conn, name)(*args, **kwargs)
        except sqlite3.DatabaseError as exc:
            self._note_error(exc)
            raise
        if isinstance(result, sqlite3.Cursor):
            self._cursors.add(result)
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
                    conn.execute(f'PRAGMA busy_timeout={entry.busy_timeout}')
            if not entry.retired and time.monotonic() - entry.last_shrink_at >= SHRINK_INTERVAL_S:
                try:
                    conn.execute('PRAGMA shrink_memory').close()
                except sqlite3.Error:
                    pass
                entry.last_shrink_at = time.monotonic()
        except sqlite3.Error:
            entry.retired = True
        finally:
            self._cursors.clear()
            self._return(entry)

    def _return(self, entry):
        to_close = []
        with _LOCK:
            pool = self._pool
            pool.leased.discard(entry)
            if entry.retired or not self._limit or entry.key in pool.idle:
                pool.closing.add(entry)
                to_close.append((pool, entry))
            else:
                entry.last_used_at = time.monotonic()
                pool.idle[entry.key] = entry
                while len(pool.idle) > self._limit:
                    evicted = pool.idle.popitem(last=False)[1]
                    pool.closing.add(evicted)
                    to_close.append((pool, evicted))
            to_close.extend(_evict_idle_locked(time.monotonic()))
        _close_entries(to_close)

    def __del__(self):
        entry = getattr(self, '_entry', None)
        if entry is not None:
            # A lease abandoned by its caller must never re-enter the idle pool.
            entry.retired = True
            self._entry = None
            self._return(entry)


def _close_entries(entries):
    for owner, entry in entries:
        try:
            _close(entry.conn)
        finally:
            with _LOCK:
                owner.closing.discard(entry)


def _evict_idle_locked(now):
    """Detach expired/oldest idle entries; caller closes them outside _LOCK."""
    global _EVICTED_TTL, _EVICTED_CAP
    to_close = []
    idle = []
    for pool in list(_POOLS):
        for key, entry in list(pool.idle.items()):
            if now - entry.last_used_at >= IDLE_TTL_SECONDS:
                popped = pool.idle.pop(key, None)
                if popped is not None:
                    pool.closing.add(popped)
                    to_close.append((pool, popped))
                    _EVICTED_TTL += 1
            else:
                idle.append((entry.last_used_at, pool, entry))
    idle.sort(key=lambda item: item[0])
    for _, pool, entry in idle[:max(0, len(idle) - MAX_TOTAL_IDLE_CONNECTIONS)]:
        popped = pool.idle.pop(entry.key, None)
        if popped is not None:
            pool.closing.add(popped)
            to_close.append((pool, popped))
            _EVICTED_CAP += 1
    return to_close


def acquire_connection(path, *, readonly=False, mode_tag='default', open_fn,
                       max_per_thread=MAX_CONNECTIONS_PER_THREAD, validate=None):
    """Borrow a handle. open_fn must use autocommit and check_same_thread=False.

    validate, when supplied, checks an idle handle outside the registry lock.
    It may return False to force a fresh open or raise to reject the database.
    """
    target = Path(path).absolute()
    try:
        observed = _identity(target)
    except PermissionError:
        close_pooled_connections(target)
        raise
    key = (_pool_path(target), readonly, mode_tag)
    limit = max(0, min(MAX_CONNECTIONS_PER_THREAD, max_per_thread))
    pool = getattr(_LOCAL, 'pool', None)
    with _LOCK:
        to_close = _evict_idle_locked(time.monotonic())
        if pool is None:
            pool = _LOCAL.pool = _ThreadPool()
            _POOLS.add(pool)
        entry = pool.idle.pop(key, None)
        if entry is not None:
            pool.leased.add(entry)
    _close_entries(to_close)
    if entry is not None:
        proxy = _PooledConnectionProxy(pool, entry, limit)
        if entry.identity == observed and limit:
            try:
                if validate is None or validate(entry.conn):
                    return proxy
            except BaseException:
                entry.retired = True
                proxy.close()
                raise
        entry.retired = True
        proxy.close()

    entry = _Entry(key)
    evicted = []
    stale_in_use = False
    with _LOCK:
        other_pools = list(_POOLS)
        for owner in other_pools:
            for stale in owner.leased | owner.closing:
                if stale.key[0] == key[0] and stale.identity != observed:
                    stale.retired = True
                    stale_in_use = True
            # A different mode or thread may still hold the old inode at this path.
            for cache_key, stale in list(owner.idle.items()):
                if cache_key[0] == key[0] and stale.identity != observed:
                    owner.idle.pop(cache_key)
                    owner.closing.add(stale)
                    evicted.append((owner, stale))
        reserved = sum(not item.retired for item in pool.leased | pool.opening)
        while limit and pool.idle and len(pool.idle) + reserved >= limit:
            previous = pool.idle.popitem(last=False)[1]
            pool.closing.add(previous)
            evicted.append((pool, previous))
        entry.retired = reserved >= limit
        pool.opening.add(entry)
    _close_entries(evicted)

    conn = None
    try:
        if stale_in_use:
            raise sqlite3.OperationalError(f'Replaced SQLite file still has an active lease: {path}')
        conn = open_fn()
        identity = _identity(target)
        if identity is None or observed is not None and observed != identity:
            raise sqlite3.OperationalError(f'SQLite file was replaced while opening: {path}')
        entry.attach(identity, conn)
    except BaseException:
        with _LOCK:
            pool.opening.discard(entry)
        if conn is not None:
            _close(conn)
        raise
    with _LOCK:
        pool.opening.discard(entry)
        pool.leased.add(entry)
    return _PooledConnectionProxy(pool, entry, limit)


def close_pooled_connections(path=None):
    """Close idle handles across threads and retire matching outstanding leases."""
    if path is not None:
        requested = Path(path)
        targets = {str(requested.resolve()), str(requested.parent.resolve() / requested.name)}
        prefixes = tuple(target.rstrip(os.sep) + os.sep for target in targets)

    def matches(entry):
        return path is None or entry.key[0] in targets or entry.key[0].startswith(prefixes)

    to_close = []
    with _LOCK:
        pools = list(_POOLS)
        for pool in pools:
            for key, entry in list(pool.idle.items()):
                if matches(entry):
                    pool.idle.pop(key)
                    pool.closing.add(entry)
                    to_close.append((pool, entry))
            for entry in pool.leased | pool.opening:
                if matches(entry):
                    entry.retired = True
    _close_entries(to_close)


def pool_stats():
    """Return a snapshot of pool occupancy for diagnostics."""
    with _LOCK:
        pools = list(_POOLS)
        result = {'threads': len(pools), 'idle': sum(len(p.idle) for p in pools),
                  'leased': sum(len(p.leased) for p in pools),
                  'opening': sum(len(p.opening) for p in pools),
                  'max_total_idle': MAX_TOTAL_IDLE_CONNECTIONS, 'idle_ttl_seconds': IDLE_TTL_SECONDS,
                  'evicted_ttl': _EVICTED_TTL, 'evicted_cap': _EVICTED_CAP}
    return result


atexit.register(close_pooled_connections)
