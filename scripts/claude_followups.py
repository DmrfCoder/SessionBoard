"""Claude follow-up queue, Hook wait tickets and per-session preferences.

Delivery model (see docs/claude-host-plan.md):
- A board follow-up is queued. Only the original session's own Stop Hook claims
  it (at the end of a turn, or while the session stands by), returning a
  `block` decision whose reason carries the follow-up. The host keeps executing.
- The next Stop with stop_hook_active proves the continuation ran -> completed.
  Any other next event means delivery cannot be proven -> uncertain, never resent.
- Waits (standby, remote approval, remote answer) are tickets the Hook process
  polls. A ticket nobody polls expires, so a killed Hook leaves nothing claimed.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time

import session_hosts

BOARD_MARKER = '【看板追问】'
STANDBY_CHOICES = (0, 5, 15, 30, 60)
WAIT_POLL_GRACE = 8          # seconds without a poll before a ticket is dropped
DECISION_TIMEOUT = 600       # remote approval / answer wait before the App takes over
REQUEST_ID = re.compile(r'^[A-Za-z0-9_-]{8,100}$')
ACTIVE_STATES = ('queued', 'delivered')


def _db():
    db = session_hosts.database()
    db.executescript('''
        CREATE TABLE IF NOT EXISTS claude_requests(
          request_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, prompt TEXT NOT NULL,
          state TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
          delivered_at REAL, answer TEXT, error TEXT);
        CREATE UNIQUE INDEX IF NOT EXISTS claude_one_open_request ON claude_requests(session_id)
          WHERE state IN ('queued','delivered');
    ''')
    return db


def _row(row):
    return dict(row) if row else None


def enqueue(session_id, request_id, prompt):
    """Queue one follow-up. Same request id is idempotent; a second open one is refused."""
    if not REQUEST_ID.fullmatch(request_id or '') or not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('invalid Claude follow-up')
    now = time.time()
    with closing(_db()) as db:
        db.execute('BEGIN IMMEDIATE')
        prior = db.execute('SELECT * FROM claude_requests WHERE request_id=?', (request_id,)).fetchone()
        if prior:
            db.commit()
            if prior['session_id'] != session_id:
                raise ValueError('request id belongs to another session')
            return _row(prior)
        if db.execute("SELECT 1 FROM claude_requests WHERE session_id=? AND state IN ('queued','delivered')",
                      (session_id,)).fetchone():
            db.commit()
            raise LookupError('已有一条追问在排队或执行中')
        db.execute('INSERT INTO claude_requests(request_id,session_id,prompt,state,created_at,updated_at) '
                   "VALUES(?,?,?,'queued',?,?)", (request_id, session_id, prompt, now, now))
        db.commit()
        return _row(db.execute('SELECT * FROM claude_requests WHERE request_id=?', (request_id,)).fetchone())


def open_request(session_id):
    with closing(_db()) as db:
        return _row(db.execute("SELECT * FROM claude_requests WHERE session_id=? AND state IN ('queued','delivered') "
                               'ORDER BY created_at LIMIT 1', (session_id,)).fetchone())


def delivered(session_id):
    with closing(_db()) as db:
        return _row(db.execute("SELECT * FROM claude_requests WHERE session_id=? AND state='delivered'",
                               (session_id,)).fetchone())


def claim(session_id):
    """Atomically move the oldest queued follow-up to delivered, or return None."""
    with closing(_db()) as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM claude_requests WHERE session_id=? AND state='delivered'", (session_id,)).fetchone():
            db.commit()
            return None
        row = db.execute("SELECT * FROM claude_requests WHERE session_id=? AND state='queued' "
                         'ORDER BY created_at LIMIT 1', (session_id,)).fetchone()
        if not row:
            db.commit()
            return None
        now = time.time()
        db.execute("UPDATE claude_requests SET state='delivered',delivered_at=?,updated_at=? WHERE request_id=?",
                   (now, now, row['request_id']))
        db.commit()
        return {**dict(row), 'state': 'delivered', 'delivered_at': now}


def _finish(session_id, state, answer=None, error=None, from_states=('delivered',)):
    marks = ','.join('?' * len(from_states))
    with closing(_db()) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute(f'SELECT * FROM claude_requests WHERE session_id=? AND state IN ({marks}) '
                         'ORDER BY created_at LIMIT 1', (session_id, *from_states)).fetchone()
        if not row:
            db.commit()
            return None
        db.execute('UPDATE claude_requests SET state=?,answer=?,error=?,updated_at=? WHERE request_id=?',
                   (state, answer, error, time.time(), row['request_id']))
        db.commit()
        return {**dict(row), 'state': state, 'answer': answer, 'error': error}


def complete(session_id, answer=None):
    return _finish(session_id, 'completed', answer=(answer or '')[:16000])


def mark_uncertain(session_id, reason):
    return _finish(session_id, 'uncertain', error=reason[:500])


def cancel(session_id):
    """Only a follow-up that has not been handed to the host can be canceled."""
    return _finish(session_id, 'canceled', from_states=('queued',))


def delivery_text(prompt):
    return BOARD_MARKER + '\n' + prompt


# ---------------------------------------------------------------- preferences

class Preferences:
    """Per-session Claude options persisted in the board data directory."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def _read(self):
        try:
            value = json.loads(self.path.read_text(encoding='utf-8'))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def get(self, session_id):
        with self.lock:
            item = self._read().get(session_id) or {}
        minutes = item.get('standby_minutes')
        return {'standby_minutes': minutes if minutes in STANDBY_CHOICES else 0,
                'away': item.get('away') is True, 'remote_allow': item.get('remote_allow') is True}

    def update(self, session_id, values):
        clean = {}
        if 'standby_minutes' in values:
            if values['standby_minutes'] not in STANDBY_CHOICES:
                raise ValueError('待命时长只能是 ' + '/'.join(map(str, STANDBY_CHOICES)) + ' 分钟')
            clean['standby_minutes'] = values['standby_minutes']
        for key in ('away', 'remote_allow'):
            if key in values:
                if not isinstance(values[key], bool):
                    raise ValueError(key + ' 必须为布尔值')
                clean[key] = values[key]
        with self.lock:
            data = self._read()
            item = {**(data.get(session_id) or {}), **clean}
            if not item.get('away'):
                item['remote_allow'] = False  # remote allow only exists inside away mode
            data[session_id] = item
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            temporary = self.path.with_name('.' + self.path.name + '.' + secrets.token_hex(4))
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
                json.dump(data, output, ensure_ascii=False)
            os.replace(temporary, self.path)
        return self.get(session_id)


# ---------------------------------------------------------------- wait tickets

class Waits:
    """In-memory tickets that a Claude Hook process polls while it holds the host."""

    def __init__(self):
        self.lock = threading.Lock()
        self.tickets = {}

    def _expire(self, now):
        for key, ticket in list(self.tickets.items()):
            if now - ticket['last_poll'] > WAIT_POLL_GRACE or (ticket['result'] is None and now > ticket['deadline'] + WAIT_POLL_GRACE):
                self.tickets.pop(key, None)

    def open(self, session_id, kind, seconds, detail=None):
        now = time.time()
        ticket = {'id': secrets.token_urlsafe(12), 'session_id': session_id, 'kind': kind,
                  'created': now, 'deadline': now + seconds, 'last_poll': now, 'detail': detail or {},
                  'result': None}
        with self.lock:
            self._expire(now)
            # One wait of a kind per session: a newer Hook supersedes an older one.
            for key, other in list(self.tickets.items()):
                if other['session_id'] == session_id and other['kind'] == kind:
                    self.tickets.pop(key)
            self.tickets[ticket['id']] = ticket
        return dict(ticket)

    def poll(self, ticket_id):
        """Return the live ticket (refreshing its heartbeat) or None if gone."""
        now = time.time()
        with self.lock:
            self._expire(now)
            ticket = self.tickets.get(ticket_id)
            if ticket is None:
                return None
            ticket['last_poll'] = now
            return dict(ticket)

    def close(self, ticket_id):
        with self.lock:
            return self.tickets.pop(ticket_id, None)

    def resolve(self, session_id, kind, ticket_id, result):
        """Record a decision for a live ticket. Returns False if it is gone or decided."""
        with self.lock:
            self._expire(time.time())
            ticket = self.tickets.get(ticket_id)
            if not ticket or ticket['session_id'] != session_id or ticket['kind'] != kind or ticket['result'] is not None:
                return False
            ticket['result'] = result
            return True

    def drop_session(self, session_id, kinds=None):
        with self.lock:
            for key, ticket in list(self.tickets.items()):
                if ticket['session_id'] == session_id and (kinds is None or ticket['kind'] in kinds):
                    self.tickets.pop(key)

    def pending(self, session_id, kind=None):
        now = time.time()
        with self.lock:
            self._expire(now)
            return [dict(t) for t in self.tickets.values() if t['session_id'] == session_id
                    and (kind is None or t['kind'] == kind) and t['result'] is None and now <= t['deadline']]


# ---------------------------------------------------------------- Hook outputs

def block_output(prompt):
    return {'decision': 'block', 'reason': delivery_text(prompt)}


def permission_output(decision, message=None):
    body = {'behavior': 'allow'} if decision == 'allow' else {
        'behavior': 'deny', 'message': message or '已在会话看板拒绝此操作'}
    return {'hookSpecificOutput': {'hookEventName': 'PermissionRequest', 'decision': body}}


def answer_output(tool_input, answers):
    updated = dict(tool_input or {})
    updated['answers'] = answers
    return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'allow',
                                   'updatedInput': updated}}


def deny_tool_output(reason):
    return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                   'permissionDecisionReason': reason}}


def describe_permission(tool_name, tool_input):
    """Human-readable approval text for the board (plan text for ExitPlanMode)."""
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    if tool_name == 'ExitPlanMode' and isinstance(tool_input.get('plan'), str):
        return 'Claude 请求批准计划：\n\n' + tool_input['plan'][:12000]
    for key in ('command', 'file_path', 'url', 'path', 'pattern'):
        if isinstance(tool_input.get(key), str):
            text = tool_input[key]
            extra = tool_input.get('description')
            return f'Claude 请求使用 {tool_name}：\n{text[:4000]}' + (f'\n\n说明：{extra[:500]}' if isinstance(extra, str) else '')
    return f'Claude 请求使用 {tool_name}：\n' + json.dumps(tool_input, ensure_ascii=False)[:4000]


def question_group(ticket):
    """Map an AskUserQuestion wait to the board's existing question form shape."""
    questions = []
    for index, item in enumerate(ticket['detail'].get('questions') or []):
        if not isinstance(item, dict) or not isinstance(item.get('question'), str):
            continue
        options = [{'label': o.get('label', ''), 'description': o.get('description', '')}
                   for o in item.get('options') or [] if isinstance(o, dict) and isinstance(o.get('label'), str)]
        title = item['question'] + ('（可多选，用逗号分隔）' if item.get('multiSelect') else '')
        questions.append({'id': f'q{index}', 'question': title, 'options': options})
    return {'kind': 'claude', 'id': ticket['id'], 'turn_id': ticket['id'], 'questions': questions}
