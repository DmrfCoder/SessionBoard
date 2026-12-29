"""Disposable, private L2 transcript windows. Failures never affect transcript reads."""
from collections import OrderedDict
from copy import deepcopy
import gzip
import json
import os
from pathlib import Path
import sqlite3
import stat
import threading
import time

from tatai import paths

MAX_ENTRIES = 512
MAX_BYTES = 32 * 1024 * 1024
MAX_OBJECT_BYTES = 2 * 1024 * 1024
_SCHEMA = '''CREATE TABLE IF NOT EXISTS transcript_tail_snapshots (
 cache_key TEXT PRIMARY KEY, session_id TEXT, content_stamp TEXT, revision INTEGER,
 window_start INTEGER, total INTEGER, has_more INTEGER, tail_size INTEGER,
 payload_blob BLOB, byte_size INTEGER, updated_at REAL);
 CREATE INDEX IF NOT EXISTS transcript_tail_updated_at ON transcript_tail_snapshots(updated_at);'''
_stores = {}
_stores_lock = threading.Lock()


class TranscriptTailStore:
    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.condition = threading.Condition()
        self.pending = OrderedDict()
        self.active = False
        self.worker = None

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for path in (self.path, Path(str(self.path) + '-wal'), Path(str(self.path) + '-shm')):
            if path.is_symlink():
                raise OSError('symlink cache refused')
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError('cache must be a regular file')
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        conn = sqlite3.connect(self.path, timeout=3)
        try:
            conn.execute('PRAGMA busy_timeout=3000')
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA synchronous=NORMAL')
            conn.executescript(_SCHEMA)
            for suffix in ('-wal', '-shm'):
                sidecar = Path(str(self.path) + suffix)
                if sidecar.exists():
                    os.chmod(sidecar, 0o600, follow_symlinks=False)
            return conn
        except Exception:
            conn.close()
            raise

    def _run(self, operation):
        try:
            return self._execute(operation)
        except Exception:
            return None

    def _execute(self, operation):
        with self.lock:
            for attempt in range(2):
                conn = None
                try:
                    conn = self._connect()
                    with conn:
                        return operation(conn)
                except sqlite3.DatabaseError as exc:
                    code = getattr(exc, 'sqlite_errorcode', 0) & 0xff
                    if attempt or code not in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
                        return None
                    if conn is not None:
                        conn.close()
                        conn = None
                    for suffix in ('', '-wal', '-shm'):
                        path = Path(str(self.path) + suffix)
                        if path.is_symlink():
                            return None
                        path.unlink(missing_ok=True)
                except Exception:
                    return None
                finally:
                    if conn is not None:
                        conn.close()
        return None

    def get_tail_snapshot(self, cache_key, content_stamp, tail=40):
        def read(conn):
            row = conn.execute('SELECT content_stamp, tail_size, payload_blob FROM transcript_tail_snapshots '
                               'WHERE cache_key=?', (cache_key,)).fetchone()
            if row is None or row[0] != str(content_stamp) or tail > row[1]:
                return None
            try:
                result = json.loads(gzip.decompress(row[2]))
                if not isinstance(result, dict) or not isinstance(result.get('messages'), list):
                    return None
            except Exception:
                conn.execute('DELETE FROM transcript_tail_snapshots WHERE cache_key=?', (cache_key,))
                return None
            conn.execute('UPDATE transcript_tail_snapshots SET updated_at=? WHERE cache_key=?',
                         (time.time(), cache_key))
            return result
        return self._run(read)

    def _write(self, cache_key, session_id, content_stamp, result, tail_size):
        try:
            blob = gzip.compress(json.dumps(result, ensure_ascii=False, separators=(',', ':')).encode(),
                                 compresslevel=1)
            if len(blob) > MAX_OBJECT_BYTES:
                return
            def write(conn):
                conn.execute('INSERT OR REPLACE INTO transcript_tail_snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                             (cache_key, session_id, str(content_stamp), result.get('revision', 0),
                              result.get('window_start', result.get('start', 0)), result.get('total', 0),
                              int(bool(result.get('has_more'))), tail_size, blob, len(blob), time.time()))
                rows = conn.execute('SELECT cache_key, byte_size FROM transcript_tail_snapshots '
                                    'ORDER BY updated_at DESC, cache_key').fetchall()
                size = 0
                for index, (key, byte_size) in enumerate(rows):
                    size += byte_size
                    if index >= MAX_ENTRIES or size > MAX_BYTES:
                        conn.execute('DELETE FROM transcript_tail_snapshots WHERE cache_key=?', (key,))
            self._run(write)
        except Exception:
            pass

    def put_tail_snapshot(self, cache_key, session_id, content_stamp, result, *, tail_size=40, sync=False):
        try:
            args = (cache_key, session_id, content_stamp, deepcopy(result), tail_size)
            if sync:
                self.flush()
                self._write(*args)
                return
            with self.condition:
                self.pending[cache_key] = args
                self.pending.move_to_end(cache_key)
                while len(self.pending) > MAX_ENTRIES:
                    self.pending.popitem(last=False)
                if self.worker is None:
                    self.worker = threading.Thread(target=self._worker, name='transcript-tail-writer', daemon=True)
                    self.worker.start()
                self.condition.notify_all()
        except Exception:
            pass

    def _worker(self):
        while True:
            with self.condition:
                while not self.pending:
                    self.condition.wait()
                _, args = self.pending.popitem(last=False)
                self.active = True
            try:
                self._write(*args)
            finally:
                with self.condition:
                    self.active = False
                    self.condition.notify_all()

    def flush(self):
        with self.condition:
            while self.pending or self.active:
                self.condition.wait()


def tail_store(board):
    # Mock boards may synthesize arbitrary attributes; only paths are accepted.
    data_dir = getattr(board, 'data_dir', None)
    if not isinstance(data_dir, (str, os.PathLike)):
        data_dir = paths.DATA_DIR
    path = Path(data_dir or paths.DATA_DIR) / 'transcript-tail-cache.sqlite'
    with _stores_lock:
        store = _stores.get(path)
        if store is None:
            store = _stores[path] = TranscriptTailStore(path)
        return store


def get_tail_snapshot(board, cache_key, content_stamp, tail=40):
    try:
        return tail_store(board).get_tail_snapshot(cache_key, content_stamp, tail)
    except Exception:
        return None


def put_tail_snapshot(board, cache_key, session_id, content_stamp, result, *, tail_size=40, sync=False):
    try:
        tail_store(board).put_tail_snapshot(cache_key, session_id, content_stamp, result,
                                            tail_size=tail_size, sync=sync)
    except Exception:
        pass


def flush(board):
    try:
        tail_store(board).flush()
    except Exception:
        pass
