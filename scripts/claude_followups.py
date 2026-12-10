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
import collections
from contextlib import closing
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)

import session_hosts
from tatai import storage as _board_storage

BOARD_MARKER = '【看板追问】'
BOARD_QUESTION_GUIDANCE = (
    '<session-board-interaction>\n'
    '这是一条看板转交的请求。如果执行某个操作需要用户本人确认，请调用 Claude 原生 AskUserQuestion。'
    '在问题中写明具体操作和对象，提供“确认”和“取消”，等待用户在该问题卡片上作答。'
    '仅在收到明确肯定答复后执行需要确认的操作。'
    '请用这个工具收集答复，因为用户在看板普通输入框里发送的追问仍会作为系统通知送达。'
    '项目或宿主指定其他授权渠道时，遵守该要求。\n'
    '</session-board-interaction>\n'
)
STANDBY_CHOICES = (0, 5, 15, 30, 60)
WAIT_POLL_GRACE = 8          # seconds without a poll before a ticket is dropped
DECISION_TIMEOUT = 600       # remote approval / answer wait before the App takes over
HEADLESS_DECISION_TIMEOUT = 60 * 60  # a background terminal has no App to take over; wait as long as the Hook may
REWAKE_TIMEOUT = 24 * 60 * 60  # the host bounds each background receiver to one day
REWAKE_VERIFY_TIMEOUT = 10    # allow the host's asynchronous transcript write to catch up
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


def queued_requests():
    with closing(_db()) as db:
        return [dict(row) for row in db.execute("SELECT * FROM claude_requests WHERE state='queued' ORDER BY created_at")]


def latest_request(session_id):
    """Restore the public state of the last durable request after a board restart."""
    with closing(_db()) as db:
        return _row(db.execute('SELECT * FROM claude_requests WHERE session_id=? '
                               'ORDER BY created_at DESC LIMIT 1', (session_id,)).fetchone())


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


def move(session_id, target):
    """Hand a still-queued follow-up to a new session; `answer` keeps where it went."""
    return _finish(session_id, 'moved', answer=target, from_states=('queued',))


def unmove(request_id):
    """Put a follow-up back in the queue when its new session could not be started."""
    with closing(_db()) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("UPDATE claude_requests SET state='queued',answer=NULL,updated_at=? WHERE request_id=? AND state='moved'",
                   (time.time(), request_id))
        db.commit()


def mark_uncertain(session_id, reason):
    return _finish(session_id, 'uncertain', error=reason[:500])


def cancel(session_id):
    """Only a follow-up that has not been handed to the host can be canceled."""
    return _finish(session_id, 'canceled', from_states=('queued',))


def delivery_text(prompt, request_id=None):
    if request_id is None:
        return BOARD_MARKER + '\n' + prompt
    if not REQUEST_ID.fullmatch(request_id):
        raise ValueError('invalid Claude request id')
    return (BOARD_MARKER + '\n<session-board-request>' + request_id +
            '</session-board-request>\n' + BOARD_QUESTION_GUIDANCE + prompt)


# ---------------------------------------------------------------- preferences

class Preferences:
    """Per-session Claude options persisted in board-state.sqlite3 (or custom JSON path)."""

    STANDARD_FILENAME = 'claude-prefs.json'

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def _use_sqlite(self):
        return self.path.name == self.STANDARD_FILENAME

    def _read(self):
        try:
            value = json.loads(self.path.read_text(encoding='utf-8'))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def get(self, session_id):
        with self.lock:
            if self._use_sqlite():
                item = _board_storage.get_session_prefs(self.path.parent, 'claude', session_id)
            else:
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
            if self._use_sqlite():
                def apply(current):
                    item = {**(current or {}), **clean}
                    if not item.get('away'):
                        item['remote_allow'] = False  # remote allow only exists inside away mode
                    return item
                _board_storage.update_session_prefs(self.path.parent, 'claude', session_id, apply)
            else:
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
        # Ticket ids carry this process's boot tag, so a ticket that vanished in a
        # board restart can be told apart from one this board closed on purpose.
        self.boot = secrets.token_hex(4)
        # Tickets this board closed on purpose (a person prompt, a new turn end,
        # delivery, the session ending). Anything else that vanished only lost
        # its heartbeat, e.g. behind one slow board answer.
        self.closed = collections.OrderedDict()

    def from_earlier_boot(self, ticket_id):
        boot, dot, _rest = ticket_id.partition('.') if isinstance(ticket_id, str) else ('', '', '')
        return bool(dot) and len(boot) == 8 and boot != self.boot

    def renewable(self, ticket_id):
        """True for a ticket id that vanished without this board closing it."""
        if self.from_earlier_boot(ticket_id):
            return True
        with self.lock:
            return (isinstance(ticket_id, str) and ticket_id.startswith(self.boot + '.')
                    and ticket_id not in self.tickets and ticket_id not in self.closed)

    def _closed(self, ticket_id):
        self.closed[ticket_id] = True
        while len(self.closed) > 4096:
            self.closed.popitem(last=False)

    def _expire(self, now):
        for key, ticket in list(self.tickets.items()):
            if now - ticket['last_poll'] > WAIT_POLL_GRACE or (ticket['result'] is None and now > ticket['deadline'] + WAIT_POLL_GRACE):
                self.tickets.pop(key, None)

    def open(self, session_id, kind, seconds, detail=None, *, replace=True):
        now = time.time()
        ticket = {'id': self.boot + '.' + secrets.token_urlsafe(12), 'session_id': session_id, 'kind': kind,
                  'created': now, 'deadline': now + seconds, 'last_poll': now, 'detail': detail or {},
                  'result': None}
        with self.lock:
            self._expire(now)
            if replace:
                for key, other in list(self.tickets.items()):
                    if other['session_id'] == session_id and other['kind'] == kind:
                        self._closed(key)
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
            self._closed(ticket_id)
            return self.tickets.pop(ticket_id, None)

    def renew(self, ticket_id, seconds):
        """Keep the host's existing listener after its completion was verified."""
        with self.lock:
            ticket = self.tickets.get(ticket_id)
            if ticket is None:
                return False
            for key, other in list(self.tickets.items()):
                if (key != ticket_id and other['session_id'] == ticket['session_id']
                        and other['kind'] == ticket['kind']):
                    self._closed(key)
                    self.tickets.pop(key)
            ticket.update(deadline=time.time() + seconds, last_poll=time.time(), detail={})
            return True

    def resolve(self, session_id, kind, ticket_id, result):
        """Record a decision for a live ticket. Returns False if it is gone or decided."""
        with self.lock:
            now = time.time()
            self._expire(now)
            ticket = self.tickets.get(ticket_id)
            if (not ticket or ticket['session_id'] != session_id or ticket['kind'] != kind
                    or now > ticket['deadline'] or ticket['result'] is not None):
                return False
            ticket['result'] = result
            return True

    def drop_session(self, session_id, kinds=None):
        with self.lock:
            for key, ticket in list(self.tickets.items()):
                if ticket['session_id'] == session_id and (kinds is None or ticket['kind'] in kinds):
                    self._closed(key)
                    self.tickets.pop(key)

    def signature(self):
        """What a watching browser needs to notice: which waits exist and which are decided."""
        with self.lock:
            return sorted([t['session_id'], t['kind'], t['id'], t['result'] is None] for t in self.tickets.values())

    def pending(self, session_id, kind=None):
        now = time.time()
        with self.lock:
            self._expire(now)
            return [dict(t) for t in self.tickets.values() if t['session_id'] == session_id
                    and (kind is None or t['kind'] == kind) and t['result'] is None and now <= t['deadline']]

    def pending_session_ids(self, kind=None):
        """Return session IDs that currently have an undecided, unexpired wait ticket."""
        now = time.time()
        with self.lock:
            self._expire(now)
            return {
                t['session_id']
                for t in self.tickets.values()
                if t.get('session_id')
                and (kind is None or t.get('kind') == kind)
                and t.get('result') is None
                and now <= t['deadline']
            }


# ---------------------------------------------------------------- Hook outputs

def block_output(prompt, request_id=None):
    return {'decision': 'block', 'reason': delivery_text(prompt, request_id)}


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
