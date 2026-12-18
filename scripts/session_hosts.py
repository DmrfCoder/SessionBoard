"""Durable host identity and TRAE Hook transport, shared by the existing service.

TRAE's encrypted chat store is neither read nor modified. Only events delivered
by the original conversation's project Hook are recorded here.
"""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import shlex
import stat
import sys
import threading
import time
import uuid

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)

try:
    from tatai import identity as _identity
except ImportError:
    _identity = None

try:
    from tatai.storage.conn_pool import acquire_connection as _acquire_connection
    from tatai.storage.wal_keeper import (
        db_and_wal_signature as _db_and_wal_signature,
        discard_stale_wal_keeper as _discard_stale_wal_keeper,
        ensure_wal_keeper as _ensure_wal_keeper,
        is_schema_initialized as _is_schema_initialized,
        mark_schema_initialized as _mark_schema_initialized,
    )
except ImportError:
    def _acquire_connection(path, *, open_fn, **kwargs):
        return open_fn()

    def _db_and_wal_signature(path):
        def _sig(p):
            try:
                st = os.stat(str(p))
                return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
            except OSError:
                return None
        return (_sig(path), _sig(Path(str(path) + '-wal')))

    def _ensure_wal_keeper(path, *, harden_permissions=True):
        return False

    def _discard_stale_wal_keeper(path):
        pass

    def _is_schema_initialized(namespace, path, *, conn=None):
        return False

    def _mark_schema_initialized(namespace, path, *, conn=None):
        return False

_ENV_DATA_DIR = _identity.ENV_DATA_DIR if _identity else 'BOARD_DATA_DIR'
_DEFAULT_DATA_DIR = (
    Path.home() / _identity.DATA_DIR_PARENT / _identity.DATA_DIR_NAME
    if _identity else Path.home() / '.codex/session-board-ui'
)

DATA_DIR = Path(os.environ.get(_ENV_DATA_DIR) or _DEFAULT_DATA_DIR)
DB = DATA_DIR/'session-hosts.sqlite3'
NAMESPACE = uuid.UUID('6d4cf61b-e707-4667-b25e-574495e376ca')
TRAE_ID = re.compile(r'[0-9a-f]{24}')
REQUEST_ID = re.compile(r'[A-Za-z0-9_-]{8,100}')


CLAUDE_ID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
ANTIGRAVITY_ID = CLAUDE_ID


def canonical(provider, native_id):
    if provider == 'codex':
        return str(uuid.UUID(native_id))
    if provider == 'claude':
        if not isinstance(native_id, str) or not CLAUDE_ID.fullmatch(native_id):
            raise ValueError('无效的 Claude 会话 ID')
        # Separate namespace: a Claude UUID can never alias a Codex thread.
        return str(uuid.uuid5(NAMESPACE, 'claude:'+native_id))
    if provider == 'antigravity':
        if not isinstance(native_id, str) or not ANTIGRAVITY_ID.fullmatch(native_id):
            raise ValueError('无效的 Antigravity 会话 ID')
        return str(uuid.uuid5(NAMESPACE, 'antigravity:'+native_id))
    if provider != 'trae' or not isinstance(native_id, str) or not TRAE_ID.fullmatch(native_id):
        raise ValueError('不支持的会话平台或原生会话 ID')
    return str(uuid.uuid5(NAMESPACE, 'trae:'+native_id))


def _check_safe_db_file(path):
    """Refuse symlinks, non-regular files, or foreign-owned SQLite DB/WAL/SHM files."""
    uid = os.getuid()
    for suffix in ('', '-wal', '-shm', '-journal'):
        target = Path(str(path) + suffix)
        try:
            info = os.lstat(str(target))
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_uid != uid:
            raise PermissionError('拒绝使用不安全的会话宿主数据库文件：%s' % target)


_read_cache_lock = threading.Lock()
_owner_load_lock = threading.Lock()
_observed_load_lock = threading.Lock()
_write_gen = 0
_owner_cache = {'fp': None, 'by_sid': {}}
_pending_native_cache = {'fp': None, 'rows': []}
_observed_cache = {
    False: {'fp': None, 'rows': []},
    True: {'fp': None, 'rows': []},
}


def _bump_read_cache():
    global _write_gen
    with _read_cache_lock:
        _write_gen += 1
        _owner_cache['fp'] = None
        _pending_native_cache['fp'] = None
        for entry in _observed_cache.values():
            entry['fp'] = None


def _harden_db_permissions(path):
    """Ensure SQLite DB and WAL/SHM sidecars are owner-only (0600)."""
    for suffix in ('', '-wal', '-shm'):
        target = Path(str(path) + suffix)
        try:
            info = os.lstat(str(target))
        except FileNotFoundError:
            continue
        if not stat.S_ISLNK(info.st_mode) and stat.S_ISREG(info.st_mode) and (info.st_mode & 0o077):
            try:
                os.chmod(str(target), 0o600)
            except OSError:
                pass


def database():
    path = DB
    _check_safe_db_file(path)
    return _acquire_connection(path, mode_tag='session-hosts', open_fn=lambda: _open_writable(path))


def _open_writable(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_safe_db_file(path)
    _discard_stale_wal_keeper(path)
    db = sqlite3.connect(path, timeout=3, isolation_level=None, check_same_thread=False)
    db.row_factory = sqlite3.Row
    try:
        if not _is_schema_initialized('session_hosts', path, conn=db):
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS session_hosts(
                  session_id TEXT PRIMARY KEY, provider TEXT NOT NULL,
                  native_session_id TEXT NOT NULL, cwd TEXT, updated_at REAL NOT NULL,
                  UNIQUE(provider,native_session_id));
                CREATE INDEX IF NOT EXISTS idx_session_hosts_updated_at ON session_hosts(updated_at);
                CREATE TABLE IF NOT EXISTS trae_turns(
                  session_id TEXT PRIMARY KEY, turn_id TEXT NOT NULL,
                  open INTEGER NOT NULL, prompt TEXT, updated_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS trae_requests(
                  request_id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                  prompt TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL,
                  turn_id TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS trae_one_active_request ON trae_requests(session_id)
                  WHERE state IN ('delivered','started');
                CREATE TABLE IF NOT EXISTS trae_approvals(
                  session_id TEXT NOT NULL, turn_id TEXT NOT NULL, command_hash TEXT NOT NULL,
                  expires_at REAL NOT NULL, PRIMARY KEY(session_id,turn_id,command_hash));
                CREATE TABLE IF NOT EXISTS trae_messages(
                  id INTEGER PRIMARY KEY AUTOINCREMENT,session_id TEXT NOT NULL,
                  turn_id TEXT NOT NULL, role TEXT NOT NULL, text TEXT NOT NULL,
                  timestamp REAL NOT NULL, UNIQUE(session_id,turn_id,role,text));
                CREATE TABLE IF NOT EXISTS trae_channel_probes(
                  request_id TEXT PRIMARY KEY,session_id TEXT NOT NULL,wait_turn_id TEXT,
                  expected_reply TEXT NOT NULL,prompt_observed_at REAL,started_at REAL,
                  completed_at REAL,passed INTEGER,report_dir TEXT,report_written INTEGER DEFAULT 0);
            ''')
            columns = {row[1] for row in db.execute('PRAGMA table_info(trae_requests)')}
            for name in ('native_nonce', 'native_error'):
                if name not in columns:
                    db.execute('ALTER TABLE trae_requests ADD COLUMN '+name+' TEXT')
            probe_columns = {row[1] for row in db.execute('PRAGMA table_info(trae_channel_probes)')}
            for name, definition in (('report_dir','TEXT'),('report_written','INTEGER DEFAULT 0')):
                if name not in probe_columns:
                    db.execute('ALTER TABLE trae_channel_probes ADD COLUMN '+name+' '+definition)
            # A native send reservation must exclude both Hook fallback and another send.
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS trae_one_native_request ON trae_requests(session_id) "
                       "WHERE state IN ('waking','uncertain','delivered','started')")
            _harden_db_permissions(path)
            _mark_schema_initialized('session_hosts', path, conn=db)
        _ensure_wal_keeper(path, harden_permissions=True)
    except BaseException:
        db.close()
        raise
    return db



def _read_connection(path, *, mode='ro'):
    def open_fn():
        _discard_stale_wal_keeper(path)
        if mode == 'immutable':
            uri = path.absolute().as_uri() + '?mode=ro&immutable=1'
        else:
            uri = path.absolute().as_uri() + '?mode=' + mode
        conn = sqlite3.connect(uri, uri=True, timeout=3, isolation_level=None, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA query_only=ON')
            if mode != 'immutable':
                # Attach the WAL before returning the lease, including on SQLite
                # builds that defer a failed open until the first read.
                conn.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchall()
                _ensure_wal_keeper(path, harden_permissions=True)
        except BaseException:
            conn.close()
            raise
        return conn

    # An immutable view can only be used for this one fallback read.
    return _acquire_connection(path, readonly=True, mode_tag=mode, open_fn=open_fn,
                               max_per_thread=0 if mode == 'immutable' else 6)


def _owner_map():
    """Load and cache the `session_hosts` table keyed by DB+WAL signature."""
    path = DB
    _check_safe_db_file(path)
    if not path.is_file():
        return {}
    with _read_cache_lock:
        fp = (str(path), _db_and_wal_signature(path), _write_gen)
        if _owner_cache['fp'] == fp:
            return _owner_cache['by_sid']
    with _owner_load_lock:
        with _read_cache_lock:
            fp = (str(path), _db_and_wal_signature(path), _write_gen)
            if _owner_cache['fp'] == fp:
                return _owner_cache['by_sid']
        by_sid = {}
        try:
            with closing(_read_connection(path, mode='rw')) as db:
                cursor = db.cursor()
                cursor.row_factory = None
                for sid, provider, native_id, cwd, updated_at in cursor.execute(
                    'SELECT session_id, provider, native_session_id, cwd, updated_at FROM session_hosts'
                ):
                    by_sid[sid] = {
                        'session_id': sid,
                        'provider': provider,
                        'native_session_id': native_id,
                        'cwd': cwd,
                        'updated_at': updated_at,
                    }
        except sqlite3.OperationalError as exc:
            if 'no such table' not in str(exc).lower():
                raise
        with _read_cache_lock:
            if _write_gen == fp[2]:
                end_sig = _db_and_wal_signature(path)
                if end_sig == fp[1]:
                    _owner_cache['fp'] = (str(path), end_sig, fp[2])
                    _owner_cache['by_sid'] = by_sid
        return by_sid


def owner(session_id):
    # Existing Codex IDs and v1 frozen requests need no migration.
    hit = _owner_map().get(session_id)
    if hit is not None:
        return dict(hit)
    return {'session_id':session_id, 'provider':'codex', 'native_session_id':session_id}



def observed_sessions(include_prompt=True):
    """Read registered hosts and their last Hook turn without creating state."""
    path = DB
    _check_safe_db_file(path)
    if not path.is_file():
        return []
    prompt_flag = bool(include_prompt)
    with _read_cache_lock:
        fp = (str(path), _db_and_wal_signature(path), _write_gen, prompt_flag)
        slot = _observed_cache[prompt_flag]
        if slot['fp'] == fp:
            return [dict(row) for row in slot['rows']]

    with _observed_load_lock:
        with _read_cache_lock:
            fp = (str(path), _db_and_wal_signature(path), _write_gen, prompt_flag)
            slot = _observed_cache[prompt_flag]
            if slot['fp'] == fp:
                return [dict(row) for row in slot['rows']]

        cols = 'h.session_id,h.provider,h.native_session_id,h.cwd,h.updated_at,t.turn_id,t.open'
        if prompt_flag:
            cols += ',t.prompt'
        sql = f'SELECT {cols} FROM session_hosts h LEFT JOIN trae_turns t ON t.session_id=h.session_id'

        def read_database(mode):
            with closing(_read_connection(path, mode=mode)) as db:
                rows = db.execute(sql).fetchall()
                if prompt_flag:
                    items = [dict(row) for row in rows]
                else:
                    items = [{**dict(row), 'prompt': None} for row in rows]
                items.sort(key=lambda r: (0, 0) if r.get('updated_at') is None else (1, r['updated_at']))
                return items

        try:
            items = read_database('ro')
        except sqlite3.OperationalError as exc:
            # Some SQLite/WAL builds accept the URI connection but defer CANTOPEN
            # until SELECT. Retry only that known opening failure, with SQL writes
            # prohibited immediately; never call this module's schema initializer.
            if 'unable to open database file' not in str(exc).lower():
                raise
            if not path.is_file():
                raise sqlite3.OperationalError('Session host DB disappeared during the read') from exc
            try:
                items = read_database('rw')
            except sqlite3.OperationalError as retry_error:
                if 'unable to open database file' not in str(retry_error).lower():
                    raise
                items = read_database('immutable')

        with _read_cache_lock:
            if _write_gen == fp[2]:
                end_sig = _db_and_wal_signature(path)
                if end_sig == fp[1]:
                    slot = _observed_cache[prompt_flag]
                    slot['fp'] = (str(path), end_sig, fp[2], prompt_flag)
                    slot['rows'] = items
        return [dict(row) for row in items]


def register(provider, native_id, cwd=None):
    sid = canonical(provider, native_id)
    # Fast-path: skip SQLite writes when the session is already registered with identical metadata.
    if DB.is_file():
        existing = _owner_map().get(sid)
        if existing is not None:
            if (existing['provider'], existing['native_session_id']) != (provider, native_id):
                raise ValueError('会话平台身份冲突')
            if cwd is None or existing.get('cwd') == cwd:
                return sid
    with closing(database()) as db:
        db.execute('BEGIN IMMEDIATE')
        prior = db.execute('SELECT * FROM session_hosts WHERE session_id=?', (sid,)).fetchone()
        if prior and (prior['provider'], prior['native_session_id']) != (provider, native_id):
            raise ValueError('会话平台身份冲突')
        if prior and (cwd is None or prior['cwd'] == cwd):
            db.commit()
            return sid
        db.execute('INSERT INTO session_hosts VALUES(?,?,?,?,?) ON CONFLICT(session_id) '
                   'DO UPDATE SET cwd=COALESCE(excluded.cwd,cwd),updated_at=excluded.updated_at',
                   (sid, provider, native_id, cwd, time.time()))
        db.commit()
    _bump_read_cache()
    return sid


def normalize_trae(raw):
    if not isinstance(raw, dict):
        raise ValueError('TRAE Hook 输入必须是对象')
    name = raw.get('hook_event_name')
    if name not in {'SessionStart','UserPromptSubmit','PreToolUse','PostToolUse','Stop','Notification'}:
        raise ValueError('不支持的 TRAE Hook')
    # Subagents cannot claim the owning conversation's workflow.
    if raw.get('agent_type') not in {None,'solo_agent','chat','builder'}:
        raise ValueError('仅接入 TRAE 原对话，不接入子智能体')
    sid = register('trae', raw.get('session_id'), raw.get('cwd'))
    now = time.time()
    with closing(database()) as db:
        db.execute('BEGIN IMMEDIATE')
        turn = db.execute('SELECT * FROM trae_turns WHERE session_id=?', (sid,)).fetchone()
        if name == 'UserPromptSubmit':
            # Steering while an open Hook turn is executing retains its identity.
            tid = turn['turn_id'] if turn and turn['open'] else 'trae-'+uuid.uuid4().hex
            prompt = raw.get('prompt')
            if not isinstance(prompt, str):
                raise ValueError('TRAE 用户请求缺少原文')
            db.execute('INSERT INTO trae_turns VALUES(?,?,1,?,?) ON CONFLICT(session_id) '
                       'DO UPDATE SET turn_id=excluded.turn_id,open=1,prompt=excluded.prompt,updated_at=excluded.updated_at',
                       (sid, tid, prompt, now))
            db.execute('INSERT OR IGNORE INTO trae_messages(session_id,turn_id,role,text,timestamp) VALUES(?,?,?,?,?)',
                       (sid, tid, 'user', prompt, now))
            rows = db.execute("SELECT * FROM trae_requests WHERE session_id=? AND native_nonce IS NOT NULL "
                              "AND state IN ('queued','waking','uncertain')", (sid,)).fetchall()
            for candidate in rows:
                if prompt == native_prompt(dict(candidate)):
                    db.execute("UPDATE trae_requests SET state='delivered',turn_id=?,native_error=NULL,updated_at=? "
                               "WHERE request_id=?", (tid, now, candidate['request_id']))
                    db.execute('INSERT OR IGNORE INTO trae_messages(session_id,turn_id,role,text,timestamp) '
                               'VALUES(?,?,?,?,?)', (sid, tid, 'user', candidate['prompt'], now))
                    db.execute('UPDATE trae_channel_probes SET prompt_observed_at=? WHERE request_id=?',
                               (now, candidate['request_id']))
                    break
        else:
            tid = turn['turn_id'] if turn and turn['open'] else None
        db.commit()
    _bump_read_cache()
    event = {**raw, 'session_id':sid, 'turn_id':tid, 'provider':'trae',
             'native_session_id':raw['session_id']}
    if name == 'SessionStart' and not event.get('source'):
        event['source'] = 'resume' if tid else 'startup'
    # Reuse tool policy names; retain the real TRAE payload in the transport.
    if name == 'PreToolUse' and raw.get('tool_name') in {'RunCommand','Shell'}:
        event['tool_name'] = 'exec_command'
    return event


def enqueue(session_id, request_id, prompt):
    if owner(session_id)['provider'] != 'trae' or not REQUEST_ID.fullmatch(request_id or ''):
        raise ValueError('TRAE 投递目标或正式请求 ID 无效')
    if not isinstance(prompt, str) or not prompt or len(prompt) > 131072:
        raise ValueError('TRAE 请求正文无效')
    digest = hashlib.sha256(prompt.encode()).hexdigest()
    with closing(database()) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM trae_requests WHERE request_id=?', (request_id,)).fetchone()
        if row and (row['session_id'] != session_id or row['digest'] != digest):
            raise ValueError('TRAE 正式请求已绑定其他目标或正文')
        if not row:
            now = time.time()
            db.execute('INSERT INTO trae_requests(request_id,session_id,prompt,digest,state,turn_id,created_at,updated_at) '
                       'VALUES(?,?,?,?,?,NULL,?,?)',
                       (request_id,session_id,prompt,digest,'queued',now,now))
        db.commit()
    _bump_read_cache()
    return request(request_id)


def request(request_id):
    with closing(database()) as db:
        row = db.execute('SELECT * FROM trae_requests WHERE request_id=?', (request_id,)).fetchone()
        return dict(row) if row else None


def active(session_id, turn_id):
    with closing(database()) as db:
        row = db.execute("SELECT * FROM trae_requests WHERE session_id=? AND turn_id=? "
                         "AND state IN ('delivered','started')", (session_id,turn_id)).fetchone()
        return dict(row) if row else None


def native_prompt(row):
    return ('<session-board-trae-native request="'+row['request_id']+'" nonce="'+row['native_nonce']+'">\n'
            +row['prompt']+'\n</session-board-trae-native>')


def pending_native():
    path = DB
    _check_safe_db_file(path)
    if not path.is_file():
        return []
    with _read_cache_lock:
        fp = (str(path), _db_and_wal_signature(path), _write_gen)
        if _pending_native_cache['fp'] == fp:
            return [dict(r) for r in _pending_native_cache['rows']]
    try:
        with closing(_read_connection(path, mode='rw')) as db:
            rows = [dict(row) for row in db.execute(
                "SELECT r.* FROM trae_requests r LEFT JOIN trae_channel_probes p ON p.request_id=r.request_id "
                "LEFT JOIN trae_turns t ON t.session_id=r.session_id "
                "WHERE r.state IN ('queued','waking','uncertain') AND "
                "(p.wait_turn_id IS NULL OR t.turn_id<>p.wait_turn_id OR t.open=0) ORDER BY r.created_at")]
    except sqlite3.OperationalError as exc:
        if 'no such table' in str(exc).lower():
            rows = []
        else:
            raise
    with _read_cache_lock:
        if _write_gen == fp[2]:
            _pending_native_cache['fp'] = (str(path), _db_and_wal_signature(path), fp[2])
            _pending_native_cache['rows'] = rows
    return [dict(r) for r in rows]


def is_probe(request_id):
    with closing(database()) as db:
        row = db.execute('SELECT * FROM trae_channel_probes WHERE request_id=?', (request_id,)).fetchone()
        return dict(row) if row else None


def enqueue_probe(session_id, request_id, prompt, expected_reply, report_dir=None, *, replace_request_id=None):
    """Atomically register technical-only probes; replace only a known unsent probe."""
    if owner(session_id)['provider'] != 'trae' or not REQUEST_ID.fullmatch(request_id or ''):
        raise ValueError('TRAE 技术验收目标或请求 ID 无效')
    if not isinstance(prompt, str) or not prompt or len(prompt) > 131072:
        raise ValueError('TRAE 技术验收正文无效')
    with closing(database()) as db:
        db.execute('BEGIN IMMEDIATE')
        if replace_request_id is not None:
            prior = db.execute(
                'SELECT r.*,p.prompt_observed_at,p.started_at,p.completed_at FROM trae_requests r '
                'JOIN trae_channel_probes p ON p.request_id=r.request_id WHERE r.request_id=?',
                (replace_request_id,)).fetchone()
            if (not prior or prior['session_id'] != session_id or prior['state'] != 'queued'
                    or any(prior[key] is not None for key in ('prompt_observed_at','started_at','completed_at'))):
                raise ValueError('只能替换同一原会话尚未投递的技术验收请求')
            db.execute("UPDATE trae_requests SET state='superseded',updated_at=? WHERE request_id=?",
                       (time.time(), replace_request_id))
        turn = db.execute('SELECT * FROM trae_turns WHERE session_id=?', (session_id,)).fetchone()
        now = time.time()
        db.execute(
            'INSERT INTO trae_requests(request_id,session_id,prompt,digest,state,turn_id,created_at,updated_at,native_nonce) '
            "VALUES(?,?,?,?,'queued',NULL,?,?,?)",
            (request_id,session_id,prompt,hashlib.sha256(prompt.encode()).hexdigest(),now,now,uuid.uuid4().hex))
        db.execute('INSERT INTO trae_channel_probes(request_id,session_id,wait_turn_id,expected_reply,report_dir) VALUES(?,?,?,?,?)',
                   (request_id, session_id, turn['turn_id'] if turn and turn['open'] else None, expected_reply, report_dir))
        # Technical probes never use passive Hook fallback or a business event.
        db.commit()
    _bump_read_cache()
    return request(request_id)


def completed_probes():
    with closing(database()) as db:
        return [dict(row) for row in db.execute(
            'SELECT * FROM trae_channel_probes WHERE completed_at IS NOT NULL AND report_dir IS NOT NULL AND report_written=0')]


def probe_reported(request_id):
    with closing(database()) as db:
        db.execute('UPDATE trae_channel_probes SET report_written=1 WHERE request_id=?',(request_id,))


def reserve_native(request_id, eligible):
    """Reserve before socket I/O, so a simultaneous Stop cannot claim the prompt."""
    with closing(database()) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM trae_requests WHERE request_id=?', (request_id,)).fetchone()
        if not row or row['state'] != 'queued':
            return None
        if not eligible(dict(row)):
            db.execute("UPDATE trae_requests SET state='superseded',updated_at=? WHERE request_id=?",
                       (time.time(), request_id))
            db.commit()
            _bump_read_cache()
            return None
        if db.execute("SELECT 1 FROM trae_requests WHERE session_id=? AND request_id<>? "
                      "AND state IN ('waking','uncertain','delivered','started')",
                      (row['session_id'], request_id)).fetchone():
            return None
        nonce = row['native_nonce'] or uuid.uuid4().hex
        db.execute("UPDATE trae_requests SET state='waking',native_nonce=?,updated_at=? WHERE request_id=?",
                   (nonce, time.time(), request_id))
        db.commit()
        _bump_read_cache()
        return {**dict(row), 'state':'waking', 'native_nonce':nonce}


def native_outcome(request_id, state, error=None, *, fallback=False):
    if state not in {'queued','waking','uncertain'}:
        raise ValueError('原生投递状态无效')
    with closing(database()) as db:
        # A genuine Hook may arrive before the relay's network response.
        db.execute("UPDATE trae_requests SET state=?,native_error=?,native_nonce=CASE WHEN ? THEN NULL "
                   "ELSE native_nonce END,updated_at=? WHERE request_id=? AND state IN ('queued','waking','uncertain')",
                   (state, error, fallback, time.time(), request_id))
    _bump_read_cache()


def claim(event, eligible=None):
    """One delivery only. A missing Hook response never triggers a second send."""
    if event['hook_event_name'] not in {'UserPromptSubmit','Stop'}:
        return None
    sid, tid = event['session_id'], event.get('turn_id')
    if not tid:
        return None
    with closing(database()) as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM trae_requests WHERE session_id=? AND state IN ('waking','uncertain','delivered','started')", (sid,)).fetchone():
            return None
        rows = db.execute("SELECT * FROM trae_requests WHERE session_id=? AND state='queued' AND native_nonce IS NULL "
                          "ORDER BY created_at,request_id", (sid,)).fetchall()
        row = None
        for candidate in rows:
            if eligible and not eligible(dict(candidate)):
                db.execute("UPDATE trae_requests SET state='superseded',updated_at=? WHERE request_id=?",
                           (time.time(),candidate['request_id']))
            else:
                row = candidate
                break
        if not row:
            db.commit()
            _bump_read_cache()
            return None
        db.execute("UPDATE trae_requests SET state='delivered',turn_id=?,updated_at=? WHERE request_id=?",
                   (tid,time.time(),row['request_id']))
        db.execute('INSERT OR IGNORE INTO trae_messages(session_id,turn_id,role,text,timestamp) VALUES(?,?,?,?,?)',
                   (sid,tid,'user',row['prompt'],time.time()))
        db.commit()
        _bump_read_cache()
        return {**dict(row), 'state':'delivered', 'turn_id':tid}


def started(event):
    if event['hook_event_name'] not in {'PreToolUse','Stop'}:
        return None
    row = active(event['session_id'], event.get('turn_id'))
    if row and row['state'] == 'delivered':
        with closing(database()) as db:
            db.execute("UPDATE trae_requests SET state='started',updated_at=? WHERE request_id=? AND state='delivered'",
                       (time.time(),row['request_id']))
            if event['hook_event_name'] == 'PreToolUse':
                db.execute('UPDATE trae_channel_probes SET started_at=? WHERE request_id=?',
                           (time.time(), row['request_id']))
        _bump_read_cache()
    return row


def finish(event):
    """Called only after all normal completion/submission gates pass."""
    if event['hook_event_name'] != 'Stop':
        return None
    row = active(event['session_id'], event.get('turn_id'))
    with closing(database()) as db:
        db.execute('BEGIN IMMEDIATE')
        if row:
            db.execute("UPDATE trae_requests SET state='completed',updated_at=? WHERE request_id=?",
                       (time.time(),row['request_id']))
        answer = event.get('last_assistant_message') or event.get('text_content')
        if isinstance(answer,str) and event.get('turn_id'):
            db.execute('INSERT OR IGNORE INTO trae_messages(session_id,turn_id,role,text,timestamp) VALUES(?,?,?,?,?)',
                       (event['session_id'],event['turn_id'],'assistant',answer,time.time()))
            if row:
                db.execute('UPDATE trae_channel_probes SET completed_at=?,passed='
                           'CASE WHEN expected_reply=? AND started_at IS NOT NULL AND prompt_observed_at IS NOT NULL '
                           'THEN 1 ELSE 0 END WHERE request_id=?',
                           (time.time(), answer.strip(), row['request_id']))
        db.execute('UPDATE trae_turns SET open=0,updated_at=? WHERE session_id=? AND turn_id=?',
                   (time.time(),event['session_id'],event.get('turn_id')))
        db.commit()
    _bump_read_cache()
    if row:
        probe = is_probe(row['request_id'])
        if probe and probe['passed']:
            path = DATA_DIR/'trae-development-scope.json'
            try:
                scope = json.loads(path.read_text())
                if scope.get('session_id') == event['session_id']:
                    path.unlink()
            except (OSError, ValueError):
                pass
    return row


def close_open_turns(session_id):
    """Close any lingering open TRAE turn for `session_id` (e.g. board stop or idle timeout)."""
    if not session_id:
        return 0
    now = time.time()
    with closing(database()) as db:
        db.execute('BEGIN IMMEDIATE')
        cur = db.execute(
            'UPDATE trae_turns SET open=0,updated_at=? WHERE session_id=? AND open=1',
            (now, session_id),
        )
        db.commit()
        _bump_read_cache()
        return cur.rowcount or 0


def approve_command(event):
    command = (event.get('tool_input') or {}).get('command') or (event.get('tool_input') or {}).get('cmd')
    if not isinstance(command,str) or not event.get('turn_id'):
        return
    with closing(database()) as db:
        db.execute('INSERT OR REPLACE INTO trae_approvals VALUES(?,?,?,?)',
                   (event['session_id'],event['turn_id'],command_hash(command),time.time()+120))


def command_hash(command):
    args=shlex.split(command)
    # Interpreter aliases/quote styles do not alter the trusted CLI arguments.
    return hashlib.sha256(json.dumps(args[1:],ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


def require_command(session_id, command, *, consume=True):
    """Bind CLI authorization to a command actually proposed in this TRAE chat."""
    if owner(session_id)['provider'] != 'trae':
        return
    digest = command_hash(command)
    with closing(database()) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT a.* FROM trae_approvals a JOIN trae_turns t ON t.session_id=a.session_id '
                         'AND t.turn_id=a.turn_id WHERE a.session_id=? AND a.command_hash=? '
                         'AND a.expires_at>? AND t.open=1', (session_id,digest,time.time())).fetchone()
        if not row:
            raise ValueError('该命令未由需求所属的 TRAE 原对话 Hook 授权')
        if consume:
            db.execute('DELETE FROM trae_approvals WHERE session_id=? AND turn_id=? AND command_hash=?',
                       (session_id,row['turn_id'],digest))
        db.commit()


def transcript(session_id):
    from tatai.core.hook_protocol import extract_leading_request_id
    from tatai.core.prompts import strip_prompt_prefixes
    with closing(database()) as db:
        rows = db.execute('SELECT * FROM trae_messages WHERE session_id=? ORDER BY id', (session_id,)).fetchall()
        requests = db.execute('SELECT request_id,turn_id,prompt FROM trae_requests '
                              'WHERE session_id=? AND turn_id IS NOT NULL', (session_id,)).fetchall()
    by_turn = {}
    for request in requests:
        by_turn.setdefault(request['turn_id'], []).append(request)
    messages = []
    for r in rows:
        item = {'role':r['role'], 'phase':'final_answer' if r['role']=='assistant' else None,
                'text':r['text'], 'timestamp':datetime.fromtimestamp(r['timestamp'],timezone.utc).isoformat(),
                'images':[], 'quote':None, 'confirmation_stage':None, 'context_attached':False}
        if r['role'] == 'assistant':
            item['reply_source'] = 'app'
        elif r['role'] == 'user':
            request_id = extract_leading_request_id(r['text'])
            if request_id:
                item['text'] = item['text'].replace(f'<session-board-request>{request_id}</session-board-request>', '', 1).lstrip()
            else:
                matches = by_turn.get(r['turn_id'], [])
                exact = [request for request in matches if request['prompt'] == r['text']]
                selected = exact if exact else matches
                if len(selected) == 1:
                    request_id = selected[0]['request_id']
            if request_id:
                item['request_id'] = request_id
            if '<tower-async-watch-status>' in item['text'] or '<tower-async-watch-paused>' in item['text']:
                item['text'] = strip_prompt_prefixes(item['text'])
        messages.append(item)
    return {'messages':messages, 'revision':rows[-1]['id'] if rows else 0,
            'source':'trae_hooks', 'history_scope':'since_hook_install'}


def request_messages(request):
    """Only the accepted task and later user steering, never previous answers."""
    with closing(database()) as db:
        rows=db.execute("SELECT role,text FROM trae_messages WHERE session_id=? AND turn_id=? ORDER BY id",
                        (request['session_id'],request['turn_id'])).fetchall()
    positions=[i for i,row in enumerate(rows) if row['role']=='user' and row['text']==request['prompt']]
    if not positions:
        raise ValueError('TRAE 本轮正式请求原文记录缺失')
    return [dict(row) for row in rows[positions[-1]:] if row['role']=='user']


def status():
    path = DB
    _check_safe_db_file(path)
    if not path.is_file():
        return {'provider':'trae','status':'not_connected','transport':'hooks','idle_wakeup':False}
    with closing(_read_connection(path, mode='rw')) as db:
        count = db.execute("SELECT count(*) FROM session_hosts WHERE provider='trae'").fetchone()[0]
        pending = db.execute("SELECT count(*) FROM trae_requests WHERE state IN ('queued','waking','uncertain')").fetchone()[0]
    from trae_native_transport import health
    relays = health()
    connected = any(item.get('ready') for item in relays)
    return {'provider':'trae','status':'hooks_observed' if count else 'not_connected',
            'transport':'native_command+hooks' if connected else 'hooks',
            'sessions':count,'queued':pending,'idle_wakeup':connected,'native_relays':relays}


def host_guidance(text):
    """The board never injects archive or workflow instructions."""
    return text
