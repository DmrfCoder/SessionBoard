"""Durable cross-device follow-up outbox persisted in session-hosts.sqlite3.

Every board-submitted follow-up (Codex, Claude, Antigravity, TRAE) is recorded
here until its user message lands in the host transcript, or it is retried or
dismissed. Read-only queries never create session_hosts.DB.
"""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import time

import session_hosts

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
  model TEXT,
  effort TEXT,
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

_cache_lock = threading.Lock()
_write_gen = 0
_stamp_cache = {'fp': None, 'by_session': {}}


def _writable_db():
    db = session_hosts.database()
    db.executescript(_SCHEMA)
    return db


def _bump_cache():
    global _write_gen
    with _cache_lock:
        _write_gen += 1
        _stamp_cache['fp'] = None


def _file_sig(path):
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _readonly_rows(sql, params=()):
    path = session_hosts.DB
    if not path.is_file():
        return []
    try:
        with closing(sqlite3.connect(str(path), timeout=3)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            return [dict(r) for r in db.execute(sql, params).fetchall()]
    except sqlite3.OperationalError as exc:
        if 'no such table' in str(exc).lower():
            return []
        raise


def _parse_json(raw, default):
    if not isinstance(raw, str) or not raw.strip():
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def _unlanded_stamps():
    path = session_hosts.DB
    if not path.is_file():
        with _cache_lock:
            _stamp_cache.update(fp=None, by_session={})
        return {}
    wal = Path(str(path) + '-wal')
    with _cache_lock:
        fp = (str(path), _file_sig(path), _file_sig(wal), _write_gen)
        if _stamp_cache['fp'] == fp:
            return _stamp_cache['by_session']
    rows = _readonly_rows(
        'SELECT session_id, request_id, state, stopped, error, updated_at '
        'FROM board_outbox WHERE landed=0 ORDER BY session_id, created_at, request_id'
    )
    grouped = {}
    for row in rows:
        grouped.setdefault(row['session_id'], []).append(row)
    by_session = {}
    for sid, items in grouped.items():
        max_upd = max(float(item['updated_at'] or 0.0) for item in items)
        parts = [
            f"{item['request_id']}:{item['state']}:{int(item['stopped'] or 0)}:{item['error'] or ''}:{float(item['updated_at'] or 0.0):.6f}"
            for item in items
        ]
        digest = hashlib.sha1('\n'.join(parts).encode('utf-8')).hexdigest()[:8]
        by_session[sid] = (len(items), max_upd, digest)
    with _cache_lock:
        if _write_gen == fp[3]:
            _stamp_cache.update(fp=fp, by_session=by_session)
    return by_session


def session_stamp(session_id):
    """Compact change marker for unlanded outbox rows of `session_id` (read-only)."""
    if not session_id:
        return ''
    entry = _unlanded_stamps().get(session_id)
    if not entry:
        return ''
    return f'{entry[0]}:{entry[1]:.6f}:{entry[2]}'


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
    for message in messages:
        if not isinstance(message, dict) or message.get('role') != 'user':
            continue
        if request_id and message.get('request_id') == request_id:
            count += 1
            continue
        msg_text = message.get('text')
        if text:
            if isinstance(msg_text, str) and (msg_text == text or text in msg_text):
                count += 1
        elif has_images and message.get('images'):
            count += 1
    return count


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
        'text': row['text'] or '',
        'imageIds': image_ids,
        'images': [
            {'url': f'/api/sessions/{session_id}/uploads/{iid}', 'alt': f'图片 {i + 1}'}
            for i, iid in enumerate(image_ids)
        ],
        'quote': quote,
        'model': row.get('model') or '',
        'effort': row.get('effort') or '',
        'state': row['state'],
        'stopped': bool(row.get('stopped')),
        'error': row.get('error') or '',
        'baselineCount': int(row.get('baseline_count') or 0),
        'baselineMatches': int(row.get('baseline_matches') or 0),
        'createdAt': float(row.get('created_at') or 0.0),
        'updatedAt': float(row.get('updated_at') or 0.0),
    }


def upsert(
    request_id,
    session_id,
    provider,
    text,
    *,
    image_ids=None,
    quote=None,
    model=None,
    effort=None,
    state='delivered',
    stopped=False,
    error=None,
    baseline_count=0,
    baseline_matches=0,
    retry_of=None,
    now=None,
):
    """Persist an accepted board follow-up; atomically supersede `retry_of` if given."""
    if state not in ALL_STATES:
        raise ValueError(f'invalid outbox state: {state}')
    ts = time.time() if now is None else float(now)
    ids = [iid for iid in (image_ids or []) if isinstance(iid, str) and iid]
    image_ids_json = json.dumps(ids, ensure_ascii=False)
    quote_json = json.dumps(quote, ensure_ascii=False) if isinstance(quote, dict) else None
    stopped_int = 1 if stopped else 0
    err = str(error)[:800] if error else None
    with closing(_writable_db()) as db:
        db.execute('BEGIN IMMEDIATE')
        if isinstance(retry_of, str) and retry_of and retry_of != request_id:
            db.execute(
                'DELETE FROM board_outbox WHERE request_id=? AND session_id=?',
                (retry_of, session_id),
            )
        db.execute(
            'INSERT INTO board_outbox('
            'request_id, session_id, provider, text, image_ids_json, quote_json, '
            'model, effort, state, stopped, error, baseline_count, baseline_matches, '
            'landed, created_at, updated_at) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?) '
            'ON CONFLICT(request_id) DO UPDATE SET '
            'state=excluded.state, stopped=excluded.stopped, error=excluded.error, '
            'landed=0, updated_at=excluded.updated_at',
            (
                request_id,
                session_id,
                provider or 'codex',
                text or '',
                image_ids_json,
                quote_json,
                model or None,
                effort or None,
                state,
                stopped_int,
                err,
                max(0, int(baseline_count or 0)),
                max(0, int(baseline_matches or 0)),
                ts,
                ts,
            ),
        )
        db.commit()
        saved = db.execute(
            'SELECT * FROM board_outbox WHERE request_id=?', (request_id,)
        ).fetchone()
    _bump_cache()
    return format_public(dict(saved))


def update_state(request_id, session_id, *, state, stopped=False, error=None, now=None):
    """Update an existing unlanded outbox row; no-op without DB creation if absent or unchanged."""
    if not request_id or not session_id or state not in ALL_STATES:
        return None
    rows = _readonly_rows(
        'SELECT state, stopped, error, landed FROM board_outbox WHERE request_id=? AND session_id=?',
        (request_id, session_id),
    )
    if not rows:
        return None
    row = rows[0]
    if int(row['landed'] or 0) != 0:
        return None
    stopped_int = 1 if stopped else 0
    err = str(error)[:800] if error else None
    if (row['state'], int(row['stopped'] or 0), row['error']) == (state, stopped_int, err):
        return False
    ts = time.time() if now is None else float(now)
    with closing(_writable_db()) as db:
        db.execute('BEGIN IMMEDIATE')
        cur = db.execute(
            'UPDATE board_outbox SET state=?, stopped=?, error=?, updated_at=? '
            'WHERE request_id=? AND session_id=? AND landed=0',
            (state, stopped_int, err, ts, request_id, session_id),
        )
        db.commit()
        changed = cur.rowcount > 0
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
    with closing(_writable_db()) as db:
        db.execute('BEGIN IMMEDIATE')
        cur = db.execute(
            'UPDATE board_outbox SET landed=1, updated_at=? '
            "WHERE request_id=? AND session_id=? AND landed=0 AND state IN ('failed','canceled')",
            (ts, request_id, session_id),
        )
        db.commit()
        changed = cur.rowcount > 0
    if changed:
        _bump_cache()
        return 'dismissed'
    return 'already_dismissed'


def list_unlanded(session_id):
    """List unlanded outbox rows for `session_id` ordered by `created_at` (read-only)."""
    if not has_unlanded(session_id):
        return []
    rows = _readonly_rows(
        'SELECT * FROM board_outbox WHERE session_id=? AND landed=0 ORDER BY created_at, request_id',
        (session_id,),
    )
    return [format_public(r) for r in rows]


def reconcile(session_id, messages, *, now=None):
    """Auto-mark unlanded outbox rows as landed once their user message appears in `messages`."""
    if not session_id or not messages or not has_unlanded(session_id):
        return 0
    rows = _readonly_rows(
        'SELECT request_id, text, image_ids_json, state, baseline_matches '
        'FROM board_outbox WHERE session_id=? AND landed=0 ORDER BY created_at, request_id',
        (session_id,),
    )
    if not rows:
        return 0
    exact_ids = {
        m.get('request_id')
        for m in messages
        if isinstance(m, dict) and m.get('role') == 'user'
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
            if exact or count_matches(messages, row['text'] or '', image_ids) > int(row['baseline_matches'] or 0):
                to_land.append(rid)
    if not to_land:
        return 0
    ts = time.time() if now is None else float(now)
    with closing(_writable_db()) as db:
        db.execute('BEGIN IMMEDIATE')
        landed = 0
        for rid in to_land:
            cur = db.execute(
                'UPDATE board_outbox SET landed=1, updated_at=? '
                'WHERE request_id=? AND session_id=? AND landed=0',
                (ts, rid, session_id),
            )
            landed += cur.rowcount
        db.commit()
    if landed:
        _bump_cache()
    return landed
