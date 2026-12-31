"""Durable cross-device follow-up outbox persisted in session-hosts.sqlite3.

Every board-submitted follow-up (Codex, Claude, Antigravity, TRAE) is recorded
here until its user message lands in the host transcript, or it is retried or
dismissed. Read-only queries never create session_hosts.DB.
"""
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import time

import session_hosts
from tatai.core.uploads import attachment_descriptor
from tatai.core.prompts import normalize_output_carrier, public_referenced_sessions

_UNSET = object()

ACTIVE_STATES = {'queued', 'delivered'}
DISMISSABLE_STATES = {'failed', 'canceled'}
RECONCILABLE_STATES = {'queued', 'delivered', 'canceled'}
ALL_STATES = {'queued', 'delivered', 'failed', 'canceled'}

_SCHEMA = '''
CREATE TABLE IF NOT EXISTS board_outbox(
  request_id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  provider TEXT NOT NULL,
  text TEXT NOT NULL,
  image_ids_json TEXT NOT NULL DEFAULT '[]',
  quote_json TEXT,
  referenced_sessions_json TEXT NOT NULL DEFAULT '[]',
  model TEXT,
  effort TEXT,
  output_carrier TEXT,
  state TEXT NOT NULL,
  stopped INTEGER NOT NULL DEFAULT 0,
  error TEXT,
  baseline_count INTEGER NOT NULL DEFAULT 0,
  baseline_matches INTEGER NOT NULL DEFAULT 0,
  landed INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_board_outbox_session
  ON board_outbox(session_id, landed, created_at);
'''

_WORKFLOW_SCHEMA = '''
CREATE TABLE IF NOT EXISTS workflow_outbox(
  request_id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  display_text TEXT NOT NULL,
  read_only INTEGER NOT NULL DEFAULT 0
);
'''

_cache_lock = threading.Lock()
_snapshot_load_lock = threading.Lock()
_write_gen = 0
_stamp_cache = {'fp': None, 'by_session': {}, 'items_by_session': {}, 'raw_by_session': {}}


def _ensure_schema(db, *, include_workflow=False):
    marker = 'followup_outbox_domains_v2'
    if not session_hosts._is_schema_initialized(marker, session_hosts.DB, conn=db):
        db.executescript(_SCHEMA)
        columns = {row[1] for row in db.execute('PRAGMA table_info(board_outbox)')}
        if 'referenced_sessions_json' not in columns:
            db.execute("ALTER TABLE board_outbox ADD COLUMN referenced_sessions_json TEXT NOT NULL DEFAULT '[]'")
        if 'output_carrier' not in columns:
            db.execute('ALTER TABLE board_outbox ADD COLUMN output_carrier TEXT')
        db.execute('CREATE INDEX IF NOT EXISTS idx_board_outbox_unlanded '
                   'ON board_outbox(session_id, created_at, request_id) WHERE landed = 0')
        session_hosts.install_domain_triggers(
            db, 'board_outbox', session_hosts.DOMAIN_BOARD_OUTBOX)
        session_hosts._mark_schema_initialized(marker, session_hosts.DB, conn=db)
    if include_workflow:
        db.executescript(_WORKFLOW_SCHEMA)


def _writable_db(*, include_workflow=False):
    path = session_hosts.DB
    session_hosts._check_safe_db_file(path)
    db = session_hosts._acquire_connection(
        path, mode_tag='session-hosts-fast',
        open_fn=lambda: session_hosts._open_writable(path, timeout=0))
    try:
        _ensure_schema(db, include_workflow=include_workflow)
        return db
    except BaseException:
        db.close()
        raise


@contextmanager
def _write_transaction(*, include_workflow=False, max_attempts=5, max_elapsed=1.5):
    started = time.monotonic()
    def retry(fn):
        return session_hosts.run_with_busy_backoff(
            fn, max_attempts=max_attempts,
            max_elapsed=max(0, max_elapsed - (time.monotonic() - started)))
    with closing(retry(lambda: _writable_db(include_workflow=include_workflow))) as db:
        try:
            retry(lambda: db.execute('BEGIN IMMEDIATE'))
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise


def _bump_cache():
    global _write_gen
    session_hosts.note_local_domain_write(session_hosts.DOMAIN_BOARD_OUTBOX)
    with _cache_lock:
        _write_gen += 1
        _stamp_cache['fp'] = None
        _stamp_cache['by_session'] = {}
        _stamp_cache['items_by_session'] = {}
        _stamp_cache['raw_by_session'] = {}


def _file_sig(path):
    try:
        st = path.stat()
        return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None


_SQLITE_IO_ERRORS = (
    'disk i/o error',
    'database or disk is full',
    'unable to open database',
)


def _is_sqlite_io_error(exc):
    msg = str(exc).lower()
    return any(token in msg for token in _SQLITE_IO_ERRORS)


def _pooled_readonly(path):
    from tatai.storage.conn_pool import acquire_connection

    def open_connection():
        db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=3,
                             isolation_level=None, check_same_thread=False)
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            db.execute('SELECT 1 FROM sqlite_master LIMIT 1')
            session_hosts._ensure_wal_keeper(path, harden_permissions=True)
            return db
        except BaseException:
            db.close()
            raise
    return acquire_connection(path, readonly=True, mode_tag='domain-ro', open_fn=open_connection)


def _readonly_rows(sql, params=()):
    path = session_hosts.DB
    try:
        if not path.is_file():
            return []
        with closing(_pooled_readonly(path)) as db:
            rows = [dict(r) for r in db.execute(sql, params).fetchall()]
        return rows
    except (sqlite3.OperationalError, OSError) as exc:
        msg = str(exc).lower()
        if 'no such table' in msg:
            return []
        if isinstance(exc, OSError) or _is_sqlite_io_error(exc) or 'readonly database' in msg:
            try:
                uri = f'{path.resolve().as_uri()}?mode=ro&immutable=1'
                with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
                    db.row_factory = sqlite3.Row
                    return [dict(r) for r in db.execute(sql, params).fetchall()]
            except (sqlite3.Error, OSError):
                return []
        raise


def _parse_json(raw, default):
    if not isinstance(raw, str) or not raw.strip():
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def _clone_public(item):
    cloned = dict(item)
    if isinstance(cloned.get('imageIds'), list):
        cloned['imageIds'] = list(cloned['imageIds'])
    if isinstance(cloned.get('images'), list):
        cloned['images'] = [dict(img) for img in cloned['images']]
    if isinstance(cloned.get('quote'), dict):
        cloned['quote'] = dict(cloned['quote'])
    cloned['referenced_sessions'] = public_referenced_sessions(cloned.get('referenced_sessions'))
    return cloned


def _snapshot_key(path):
    fp, revs, ready = session_hosts.domain_revisions(path)
    inode = fp[1][0][:2] if fp[1][0] is not None else None
    version = revs[session_hosts.DOMAIN_BOARD_OUTBOX] if session_hosts.DOMAIN_BOARD_OUTBOX in ready else fp
    with _cache_lock:
        return str(path), inode, version, _write_gen


def _unlanded_snapshot():
    path = session_hosts.DB
    if not path.is_file():
        with _cache_lock:
            _stamp_cache.update(fp=None, by_session={}, items_by_session={}, raw_by_session={})
        return {}, {}, {}
    fp = _snapshot_key(path)
    with _cache_lock:
        if _stamp_cache['fp'] == fp:
            return _stamp_cache['by_session'], _stamp_cache['items_by_session'], _stamp_cache['raw_by_session']
    with _snapshot_load_lock:
        fp = _snapshot_key(path)
        with _cache_lock:
            if _stamp_cache['fp'] == fp:
                return _stamp_cache['by_session'], _stamp_cache['items_by_session'], _stamp_cache['raw_by_session']
        rows = _readonly_rows(
            'SELECT * FROM board_outbox WHERE landed=0 ORDER BY session_id, created_at, request_id'
        )
        workflow = {}
        if any(row['request_id'].startswith('workflow_') for row in rows):
            workflow = {
                row['request_id']: row for row in _readonly_rows(
                    'SELECT workflow_outbox.* FROM workflow_outbox JOIN board_outbox USING(request_id) WHERE board_outbox.landed=0'
                )
            }
        for row in rows:
            row.update(workflow.get(row['request_id'], {}))
        raw_by_session = {}
        items_by_session = {}
        for row in rows:
            sid = row['session_id']
            raw_by_session.setdefault(sid, []).append(row)
            items_by_session.setdefault(sid, []).append(format_public(row))
        by_session = {}
        for sid, items in raw_by_session.items():
            max_upd = max(float(item['updated_at'] or 0.0) for item in items)
            parts = [
                f"{item['request_id']}:{item['state']}:{int(item['stopped'] or 0)}:{item['error'] or ''}:{float(item['updated_at'] or 0.0):.6f}"
                for item in items
            ]
            digest = hashlib.sha1('\n'.join(parts).encode('utf-8')).hexdigest()[:8]
            by_session[sid] = (len(items), max_upd, digest)
        after_key = _snapshot_key(path)
        with _cache_lock:
            if after_key == fp and _write_gen == fp[3]:
                _stamp_cache.update(fp=fp, by_session=by_session,
                                    items_by_session=items_by_session,
                                    raw_by_session=raw_by_session)
        return by_session, items_by_session, raw_by_session


def _unlanded_stamps():
    return _unlanded_snapshot()[0]


def unlanded_stamps():
    """Return cached ``session_id -> (count, max_updated_at, digest)`` snapshot (read-only)."""
    return _unlanded_stamps()


def format_session_stamp(entry):
    """Format a single entry from :func:`unlanded_stamps` into the compact stamp string."""
    if not entry:
        return ''
    return f'{entry[0]}:{entry[1]:.6f}:{entry[2]}'


def session_stamp(session_id):
    """Compact change marker for unlanded outbox rows of `session_id` (read-only)."""
    if not session_id:
        return ''
    return format_session_stamp(_unlanded_stamps().get(session_id))


def global_stamp():
    """Compact change marker across all sessions' unlanded outbox rows (read-only)."""
    stamps = _unlanded_stamps()
    if not stamps:
        return ''
    return '|'.join(
        f'{sid}={cnt}:{upd:.6f}:{dig}'
        for sid, (cnt, upd, dig) in sorted(stamps.items())
    )


def has_unlanded(session_id):
    if not session_id:
        return False
    return session_id in _unlanded_stamps()


def request_session(request_id):
    rows = _readonly_rows('SELECT session_id FROM workflow_outbox WHERE request_id=?', (request_id,))
    if not rows:
        rows = _readonly_rows('SELECT session_id FROM board_outbox WHERE request_id=?', (request_id,))
    return rows[0]['session_id'] if rows else None


def request_status(session_id, request_id):
    rows = _readonly_rows('SELECT state,landed FROM board_outbox WHERE session_id=? AND request_id=?',
                          (session_id, request_id))
    if rows:
        return {'status': rows[0]['state'], 'landed': bool(rows[0]['landed'])}
    return None


def has_request(session_id, request_id):
    if not session_id or not request_id:
        return False
    return bool(_readonly_rows(
        'SELECT 1 FROM board_outbox WHERE request_id=? AND session_id=?',
        (request_id, session_id),
    ))


def map_followup_status(status, *, stopped=False, error=None):
    """Map an in-memory followup dict status to `(outbox_state, stopped, error)`."""
    if status in {'waiting_session', 'waiting_relay'}:
        return ('queued', False, None)
    if status in {'starting', 'running', 'completed', 'needs_approval'}:
        return ('delivered', False, None)
    if status == 'canceled':
        return ('canceled', False, None)
    if status == 'failed':
        if stopped:
            return ('canceled', True, None)
        err = str(error)[:800] if error else None
        return ('failed', False, err)
    return None


def count_matches(messages, text, image_ids=None, request_id=None):
    """Count user messages in `messages` matching this follow-up (same logic as dashboard JS)."""
    if not messages:
        return 0
    count = 0
    has_images = bool(image_ids)
    workflow = isinstance(request_id, str) and request_id.startswith('workflow_')
    for message in messages:
        if not isinstance(message, dict) or message.get('role') != 'user':
            continue
        if request_id and message.get('request_id') == request_id:
            count += 1
            continue
        if workflow and message.get('request_id'):
            # Older transcripts can lack a marker, but a different marker rules out a match.
            continue
        msg_text = message.get('text')
        if text:
            if isinstance(msg_text, str) and (msg_text == text or text in msg_text):
                count += 1
        elif has_images and message.get('images'):
            count += 1
    return count


def _is_workflow_row(row):
    return row['request_id'].startswith('workflow_') or 'display_text' in row


def format_public(row):
    """Convert a DB row dict into the frontend `/followup` outbox item shape."""
    session_id = row['session_id']
    raw_ids = _parse_json(row.get('image_ids_json'), [])
    image_ids = [iid for iid in raw_ids if isinstance(iid, str) and iid] if isinstance(raw_ids, list) else []
    quote = _parse_json(row.get('quote_json'), None)
    if not isinstance(quote, dict):
        quote = None
    return {
        'requestId': row['request_id'],
        'text': row.get('display_text') or row['text'] or '',
        'imageIds': image_ids,
        'images': [
            attachment_descriptor(session_id, iid, i + 1)
            for i, iid in enumerate(image_ids)
        ],
        'quote': quote,
        'referenced_sessions': _row_references(row),
        'model': row.get('model') or '',
        'effort': row.get('effort') or '',
        'state': row['state'],
        'stopped': bool(row.get('stopped')),
        'error': row.get('error') or '',
        'baselineCount': int(row.get('baseline_count') or 0),
        'baselineMatches': int(row.get('baseline_matches') or 0),
        'createdAt': float(row.get('created_at') or 0.0),
        'updatedAt': float(row.get('updated_at') or 0.0),
        **({'system_trigger': True, 'triggerKind': 'workflow'} if _is_workflow_row(row) else {}),
    }


def upsert(
    request_id,
    session_id,
    provider,
    text,
    *,
    image_ids=None,
    quote=None,
    referenced_sessions=None,
    model=None,
    effort=None,
    output_carrier=None,
    state='delivered',
    stopped=False,
    error=None,
    baseline_count=0,
    baseline_matches=0,
    retry_of=None,
    workflow=None,
    now=None,
):
    """Persist an accepted board follow-up; atomically supersede `retry_of` if given."""
    if state not in ALL_STATES:
        raise ValueError(f'invalid outbox state: {state}')
    ts = time.time() if now is None else float(now)
    ids = [iid for iid in (image_ids or []) if isinstance(iid, str) and iid]
    image_ids_json = json.dumps(ids, ensure_ascii=False)
    quote_json = json.dumps(quote, ensure_ascii=False) if isinstance(quote, dict) else None
    refs_json = json.dumps(public_referenced_sessions(referenced_sessions), ensure_ascii=False)
    carrier = normalize_output_carrier(output_carrier)
    stopped_int = 1 if stopped else 0
    err = str(error)[:800] if error else None
    with _write_transaction(include_workflow=workflow is not None) as db:
        if isinstance(retry_of, str) and retry_of and retry_of != request_id:
            db.execute(
                'DELETE FROM board_outbox WHERE request_id=? AND session_id=?',
                (retry_of, session_id),
            )
        db.execute(
            'INSERT INTO board_outbox('
            'request_id, session_id, provider, text, image_ids_json, quote_json, referenced_sessions_json, '
            'model, effort, output_carrier, state, stopped, error, baseline_count, baseline_matches, '
            'landed, created_at, updated_at) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?) '
            'ON CONFLICT(request_id) DO UPDATE SET '
            'output_carrier=COALESCE(excluded.output_carrier, board_outbox.output_carrier), '
            'state=excluded.state, stopped=excluded.stopped, error=excluded.error, '
            'landed=0, updated_at=excluded.updated_at',
            (
                request_id,
                session_id,
                provider or 'codex',
                text or '',
                image_ids_json,
                quote_json,
                refs_json,
                model or None,
                effort or None,
                carrier,
                state,
                stopped_int,
                err,
                max(0, int(baseline_count or 0)),
                max(0, int(baseline_matches or 0)),
                ts,
                ts,
            ),
        )
        if workflow is not None:
            db.execute(
                'INSERT OR IGNORE INTO workflow_outbox(request_id, session_id, display_text, read_only) VALUES(?,?,?,?)',
                (request_id, session_id, workflow['display_text'], int(workflow['read_only'])),
            )

        saved = db.execute(
            'SELECT * FROM board_outbox WHERE request_id=?', (request_id,)
        ).fetchone()
    _bump_cache()
    row = dict(saved)
    if workflow is not None:
        row['display_text'] = workflow['display_text']
    return format_public(row)


def _row_references(row):
    return public_referenced_sessions(_parse_json(row.get('referenced_sessions_json'), []))


def edit_queued(session_id, request_id, text, referenced_sessions, *, output_carrier=_UNSET):
    """Update the display content, references, and optional per-turn carrier while queued."""
    encoded = json.dumps(public_referenced_sessions(referenced_sessions), ensure_ascii=False)
    with _write_transaction() as db:
        if output_carrier is _UNSET:
            changed = db.execute(
                "UPDATE board_outbox SET text=?, referenced_sessions_json=?, updated_at=? "
                "WHERE session_id=? AND request_id=? AND state='queued' AND landed=0",
                (text, encoded, time.time(), session_id, request_id),
            ).rowcount
        else:
            carrier = normalize_output_carrier(output_carrier)
            changed = db.execute(
                "UPDATE board_outbox SET text=?, referenced_sessions_json=?, output_carrier=?, updated_at=? "
                "WHERE session_id=? AND request_id=? AND state='queued' AND landed=0",
                (text, encoded, carrier, time.time(), session_id, request_id),
            ).rowcount
    if changed:
        _bump_cache()
    return bool(changed)


def references_for_team_messages(session_id, request_ids):
    """Recover the reference chips for queued turns that have landed in the team ledger."""
    refs = {}
    for offset in range(0, len(request_ids), 500):
        batch = request_ids[offset:offset + 500]
        placeholders = ','.join('?' for _ in batch)
        try:
            rows = _readonly_rows(
                'SELECT request_id, referenced_sessions_json FROM board_outbox '
                f"WHERE session_id=? AND provider='team' AND request_id IN ({placeholders})",
                (session_id, *batch),
            )
        except sqlite3.OperationalError as exc:
            if 'no such column: referenced_sessions_json' in str(exc):
                return refs
            raise
        for row in rows:
            if public := _row_references(row):
                refs[row['request_id']] = public
    return refs


def update_state(request_id, session_id, *, state, stopped=False, error=None, now=None):
    """Update a receipt, retaining terminal failures for landed workflow messages."""
    if not request_id or not session_id or state not in ALL_STATES:
        return None
    keep_terminal = request_id.startswith('workflow_') and state in {'failed', 'canceled'}
    try:
        stopped_int = 1 if stopped else 0
        err = str(error)[:800] if error else None
        cached_rows = _unlanded_snapshot()[2].get(session_id)
        if cached_rows is not None:
            cached = next((r for r in cached_rows if r.get('request_id') == request_id), None)
            if cached is not None and (cached['state'], int(cached['stopped'] or 0), cached['error']) == (state, stopped_int, err):
                return False
        rows = _readonly_rows(
            'SELECT state, stopped, error, landed FROM board_outbox WHERE request_id=? AND session_id=?',
            (request_id, session_id),
        )
        if not rows:
            return None
        row = rows[0]
        if int(row['landed'] or 0) != 0 and not keep_terminal:
            return None
        if (row['state'], int(row['stopped'] or 0), row['error']) == (state, stopped_int, err):
            return False
        ts = time.time() if now is None else float(now)
        with _write_transaction() as db:
            cur = db.execute(
                'UPDATE board_outbox SET state=?, stopped=?, error=?, updated_at=? '
                'WHERE request_id=? AND session_id=? AND (landed=0 OR ?)',
                (state, stopped_int, err, ts, request_id, session_id, keep_terminal),
            )

            changed = cur.rowcount > 0
    except sqlite3.OperationalError as exc:
        if _is_sqlite_io_error(exc):
            return False
        raise
    except OSError:
        return False
    if changed:
        _bump_cache()
    return changed


def sync_from_followup(session_id, request_id, *, status, stopped=False, error=None, now=None):
    """Synchronize an existing outbox row from a `board.followups` state update."""
    mapped = map_followup_status(status, stopped=stopped, error=error)
    if mapped is None:
        return None
    state, is_stopped, err = mapped
    return update_state(request_id, session_id, state=state, stopped=is_stopped, error=err, now=now)


def dismiss(session_id, request_id, *, now=None):
    """Dismiss a failed or canceled outbox row across all devices.

    Returns 'dismissed', 'already_dismissed', 'missing', or 'active'.
    """
    if not session_id or not request_id:
        return 'missing'
    rows = _readonly_rows(
        'SELECT state, landed FROM board_outbox WHERE request_id=? AND session_id=?',
        (request_id, session_id),
    )
    if not rows:
        return 'missing'
    row = rows[0]
    if int(row['landed'] or 0) != 0:
        return 'already_dismissed'
    if row['state'] not in DISMISSABLE_STATES:
        return 'active'
    ts = time.time() if now is None else float(now)
    with _write_transaction() as db:
        cur = db.execute(
            'UPDATE board_outbox SET landed=1, updated_at=? '
            "WHERE request_id=? AND session_id=? AND landed=0 AND state IN ('failed','canceled')",
            (ts, request_id, session_id),
        )

        changed = cur.rowcount > 0
    if changed:
        _bump_cache()
        return 'dismissed'
    return 'already_dismissed'


def list_unlanded(session_id):
    """List unlanded outbox rows for `session_id` ordered by `created_at` (read-only, memory-cached)."""
    if not session_id:
        return []
    items = _unlanded_snapshot()[1].get(session_id)
    if not items:
        return []
    return [_clone_public(item) for item in items]


def list_unlanded_by_session(*, for_recovery=False):
    """Return `{session_id: [public_outbox_item, ...]}` across all sessions (read-only, memory-cached)."""
    _, items_by_session, raw_by_session = _unlanded_snapshot()
    if for_recovery:
        return {
            sid: [
                dict(
                    format_public(row),
                    provider=row.get('provider'),
                    text=row['text'],
                    output_carrier=normalize_output_carrier(row.get('output_carrier')),
                    workflow_read_only=bool(row.get('read_only')),
                )
                for row in rows
            ]
            for sid, rows in raw_by_session.items()
        }
    return {
        sid: [_clone_public(item) for item in items]
        for sid, items in items_by_session.items()
        if items
    }


def reconcile(session_id, messages, *, now=None):
    """Settle outbox rows once their transcript entry appears."""
    if not session_id or not messages:
        return 0
    rows = _unlanded_snapshot()[2].get(session_id)
    if not rows:
        return 0
    exact_ids = {
        m.get('request_id')
        for m in messages
        if isinstance(m, dict) and (m.get('role') == 'user' or m.get('kind') == 'system_trigger')
        and isinstance(m.get('request_id'), str) and m.get('request_id')
    }
    to_land = []
    for row in rows:
        rid = row['request_id']
        exact = rid in exact_ids
        state = row['state']
        if state == 'failed':
            if exact:
                to_land.append(rid)
        elif state in RECONCILABLE_STATES:
            raw_ids = _parse_json(row.get('image_ids_json'), [])
            image_ids = raw_ids if isinstance(raw_ids, list) else []
            if exact or count_matches(messages, row['text'] or '', image_ids, rid) > int(row['baseline_matches'] or 0):
                to_land.append(rid)
    if not to_land:
        return 0
    ts = time.time() if now is None else float(now)
    try:
        with _write_transaction() as db:
            landed = 0
            for rid in to_land:
                cur = db.execute(
                    'UPDATE board_outbox SET landed=1, updated_at=? '
                    'WHERE request_id=? AND session_id=? AND landed=0',
                    (ts, rid, session_id),
                )
                landed += cur.rowcount

    except sqlite3.OperationalError as exc:
        if _is_sqlite_io_error(exc):
            return 0
        raise
    except OSError:
        return 0
    if landed:
        _bump_cache()
    return landed
