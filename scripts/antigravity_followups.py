"""Antigravity follow-up queue, Hook wait tickets and per-session preferences.

Delivery model:
- A board follow-up is queued in SQLite (`antigravity_requests`).
- Only the original session's own `Stop` Hook (when `fullyIdle` is true and the
  turn was not canceled or errored) claims the oldest queued follow-up and
  returns `{"decision": "continue", "reason": ...}`.
- Subsequent `PreInvocation` / `PreToolUse` / `PostInvocation` marks the
  delivered request `progressed=1`, and the next normal `Stop` (or transcript
  receipt) completes it. Any interruption without proof marks it `uncertain`
  and never resends.
- Antigravity Hooks run synchronously (no async background receiver), so holding
  `Stop` keeps Desktop UI in "Working" and queues local user input. Therefore
  desktop sessions default to `0` (no standby) and finish immediately.
- Board-launched headless `agy` CLI sessions default to a 15-minute Standby
  Window, and enabling Away Mode on a desktop session automatically turns on a
  15-minute Standby Window (restoring to `0` when Away Mode is turned off unless
  standby was adjusted manually).
"""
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

from claude_followups import Waits
import session_hosts
from tatai import storage as _board_storage

BOARD_MARKER = '【看板追问】'
BOARD_QUESTION_GUIDANCE = (
    '<session-board-interaction>\n'
    '这是一条看板转交的请求。如果执行某个操作需要用户本人确认或做选择，请调用 Antigravity 原生 ask_question 工具提问，'
    '在问题中写明具体操作与选项，等待用户在看板问题卡片上作答后再继续执行。\n'
    '</session-board-interaction>\n'
)
STANDBY_CHOICES = (0, 5, 15, 30, 60)
DEFAULT_STANDBY_MINUTES = 0
AUTO_STANDBY_MINUTES = 15
DECISION_TIMEOUT = 600
HEADLESS_DECISION_TIMEOUT = 60 * 60
REQUEST_ID = re.compile(r'^[A-Za-z0-9_-]{8,100}$')


def _db():
    db = session_hosts.database()
    db.executescript('''
        CREATE TABLE IF NOT EXISTS antigravity_requests(
          request_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, prompt TEXT NOT NULL,
          state TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
          delivered_at REAL, progressed INTEGER DEFAULT 0, answer TEXT, error TEXT);
        CREATE UNIQUE INDEX IF NOT EXISTS antigravity_one_open_request ON antigravity_requests(session_id)
          WHERE state IN ('queued','delivered');
    ''')
    return db


def _row(row):
    return dict(row) if row else None


def enqueue(session_id, request_id, prompt):
    """Queue one follow-up. Same request id is idempotent; a second open one is refused."""
    if not REQUEST_ID.fullmatch(request_id or '') or not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('invalid Antigravity follow-up')
    now = time.time()
    with closing(_db()) as db:
        db.execute('BEGIN IMMEDIATE')
        prior = db.execute('SELECT * FROM antigravity_requests WHERE request_id=?', (request_id,)).fetchone()
        if prior:
            db.commit()
            if prior['session_id'] != session_id:
                raise ValueError('request id belongs to another session')
            return _row(prior)
        if db.execute("SELECT 1 FROM antigravity_requests WHERE session_id=? AND state IN ('queued','delivered')",
                      (session_id,)).fetchone():
            db.commit()
            raise LookupError('已有一条追问在排队或执行中')
        db.execute('INSERT INTO antigravity_requests(request_id,session_id,prompt,state,created_at,updated_at) '
                   "VALUES(?,?,?,'queued',?,?)", (request_id, session_id, prompt, now, now))
        db.commit()
        return _row(db.execute('SELECT * FROM antigravity_requests WHERE request_id=?', (request_id,)).fetchone())


def open_request(session_id):
    with closing(_db()) as db:
        return _row(db.execute("SELECT * FROM antigravity_requests WHERE session_id=? AND state IN ('queued','delivered') "
                               'ORDER BY created_at LIMIT 1', (session_id,)).fetchone())


def latest_request(session_id):
    with closing(_db()) as db:
        return _row(db.execute('SELECT * FROM antigravity_requests WHERE session_id=? '
                               'ORDER BY created_at DESC LIMIT 1', (session_id,)).fetchone())


def delivered(session_id):
    with closing(_db()) as db:
        return _row(db.execute("SELECT * FROM antigravity_requests WHERE session_id=? AND state='delivered'",
                               (session_id,)).fetchone())


def claim(session_id):
    """Atomically move the oldest queued follow-up to delivered, or return None."""
    with closing(_db()) as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM antigravity_requests WHERE session_id=? AND state='delivered'", (session_id,)).fetchone():
            db.commit()
            return None
        row = db.execute("SELECT * FROM antigravity_requests WHERE session_id=? AND state='queued' "
                         'ORDER BY created_at LIMIT 1', (session_id,)).fetchone()
        if not row:
            db.commit()
            return None
        now = time.time()
        db.execute("UPDATE antigravity_requests SET state='delivered',delivered_at=?,progressed=0,updated_at=? WHERE request_id=?",
                   (now, now, row['request_id']))
        db.commit()
        return {**dict(row), 'state': 'delivered', 'delivered_at': now, 'progressed': 0}


def mark_progressed(session_id):
    """Record that the host entered a model/tool step after claiming a follow-up."""
    with closing(_db()) as db:
        db.execute("UPDATE antigravity_requests SET progressed=1,updated_at=? WHERE session_id=? AND state='delivered'",
                   (time.time(), session_id))


def _finish(session_id, state, answer=None, error=None, from_states=('delivered',)):
    marks = ','.join('?' * len(from_states))
    with closing(_db()) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute(f'SELECT * FROM antigravity_requests WHERE session_id=? AND state IN ({marks}) '
                         'ORDER BY created_at LIMIT 1', (session_id, *from_states)).fetchone()
        if not row:
            db.commit()
            return None
        db.execute('UPDATE antigravity_requests SET state=?,answer=?,error=?,updated_at=? WHERE request_id=?',
                   (state, answer, error, time.time(), row['request_id']))
        db.commit()
        return {**dict(row), 'state': state, 'answer': answer, 'error': error}


def complete(session_id, answer=None):
    return _finish(session_id, 'completed', answer=(answer or '')[:16000])


def mark_uncertain(session_id, reason):
    return _finish(session_id, 'uncertain', error=reason[:500])


def cancel(session_id):
    return _finish(session_id, 'canceled', from_states=('queued',))


def delivery_text(prompt, request_id=None):
    if request_id is None:
        return BOARD_MARKER + '\n' + prompt
    if not REQUEST_ID.fullmatch(request_id):
        raise ValueError('invalid Antigravity request id')
    return (BOARD_MARKER + '\n<session-board-request>' + request_id +
            '</session-board-request>\n' + BOARD_QUESTION_GUIDANCE + prompt)


class Preferences:
    """Per-session Antigravity options persisted in board-state.sqlite3 (or custom JSON path)."""

    STANDARD_FILENAME = 'antigravity-prefs.json'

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

    @staticmethod
    def _default_standby(headless=False):
        return AUTO_STANDBY_MINUTES if headless else DEFAULT_STANDBY_MINUTES

    def get(self, session_id, *, headless=False):
        with self.lock:
            if self._use_sqlite():
                item = _board_storage.get_session_prefs(self.path.parent, 'antigravity', session_id)
            else:
                item = self._read().get(session_id) or {}
        default_minutes = self._default_standby(headless)
        minutes = item.get('standby_minutes', default_minutes)
        return {'standby_minutes': minutes if minutes in STANDBY_CHOICES else default_minutes,
                'away': item.get('away') is True, 'remote_allow': item.get('remote_allow') is True}

    def update(self, session_id, values, *, headless=False):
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

        def compute(current):
            current = current or {}
            default_minutes = self._default_standby(headless)
            was_away = current.get('away') is True
            current_minutes = current.get('standby_minutes', default_minutes)
            if current_minutes not in STANDBY_CHOICES:
                current_minutes = default_minutes
            item = {'standby_minutes': current_minutes, **current, **clean}
            if 'standby_minutes' in clean:
                item.pop('standby_auto_by_away', None)
            elif 'away' in clean:
                if clean['away'] and not was_away and not current_minutes:
                    item['standby_minutes'] = AUTO_STANDBY_MINUTES
                    item['standby_auto_by_away'] = True
                elif not clean['away'] and current.get('standby_auto_by_away') is True:
                    item['standby_minutes'] = 0
                    item.pop('standby_auto_by_away', None)
            if not item.get('away'):
                item['remote_allow'] = False
            return item

        with self.lock:
            if self._use_sqlite():
                _board_storage.update_session_prefs(self.path.parent, 'antigravity', session_id, compute)
            else:
                data = self._read()
                data[session_id] = compute(data.get(session_id))
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                temporary = self.path.with_name('.' + self.path.name + '.' + secrets.token_hex(4))
                descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
                    json.dump(data, output, ensure_ascii=False)
                os.replace(temporary, self.path)
        return self.get(session_id, headless=headless)


# ---------------------------------------------------------------- Hook outputs

def continue_output(prompt, request_id=None):
    return {'decision': 'continue', 'reason': delivery_text(prompt, request_id)}


def allow_stop_output():
    return {'decision': 'allow'}


def allow_tool_output():
    return {'decision': 'allow'}


def auto_approve_tool_output():
    return {'decision': 'auto_approve'}


def deny_tool_output(reason):
    return {'decision': 'deny', 'reason': reason}


def terminate_invocation_output(reason):
    return {'terminationBehavior': 'terminate',
            'injectSteps': [{'errorMessage': {'userMessage': reason}}]}


def answer_question_output(questions, answers):
    """Return user answers through PreToolUse deny reason so ask_question does not block in UI."""
    if isinstance(answers, dict) and isinstance(answers.get('__direct_followup__'), str) and answers['__direct_followup__'].strip():
        return {
            'decision': 'deny',
            'reason': (
                '用户跳过了提问选项卡片，直接发来了新的追问指示'
                '（无需再次调用 ask_question 询问同一问题，请直接按以下用户追问继续执行）：\n\n'
                + answers['__direct_followup__'].strip()
            ),
        }
    lines = ['用户在会话看板已回答你的提问（无需再次调用 ask_question 询问同一问题，请直接按以下答复继续执行）：']
    for item in questions or []:
        if not isinstance(item, dict):
            continue
        qtext = item.get('question')
        if isinstance(qtext, str) and qtext in answers:
            lines.append(f'- {qtext}：{answers[qtext]}')
    return {'decision': 'deny', 'reason': '\n'.join(lines)}


def describe_permission(tool_name, tool_input):
    """Human-readable approval text for Antigravity run_command in Away Mode."""
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    command = (tool_input.get('CommandLine') or tool_input.get('commandLine')
               or tool_input.get('command') or '')
    summary = tool_input.get('toolSummary') or tool_input.get('description') or ''
    cwd = tool_input.get('Cwd') or tool_input.get('cwd') or ''
    if isinstance(command, str) and command.strip():
        parts = [f'Antigravity 请求执行终端命令：\n{command[:4000]}']
        if isinstance(cwd, str) and cwd.strip():
            parts.append(f'工作目录：{cwd[:500]}')
        if isinstance(summary, str) and summary.strip():
            parts.append(f'说明：{summary[:500]}')
        return '\n\n'.join(parts)
    return f'Antigravity 请求使用 {tool_name}：\n' + json.dumps(tool_input, ensure_ascii=False)[:4000]


def question_group(ticket):
    """Map an Antigravity ask_question wait to the board's existing question form shape."""
    questions = []
    for index, item in enumerate(ticket['detail'].get('questions') or []):
        if not isinstance(item, dict) or not isinstance(item.get('question'), str):
            continue
        options = []
        for opt in item.get('options') or []:
            if isinstance(opt, str) and opt.strip():
                options.append({'label': opt.strip(), 'description': ''})
            elif isinstance(opt, dict) and isinstance(opt.get('label'), str):
                options.append({'label': opt.get('label', ''), 'description': opt.get('description', '')})
        multi = bool(item.get('is_multi_select') or item.get('isMultiSelect') or item.get('multiSelect'))
        title = item['question'] + ('（可多选）' if multi else '')
        questions.append({'id': f'q{index}', 'question': title, 'options': options, 'multi': multi})
    return {'kind': 'antigravity', 'id': ticket['id'], 'turn_id': ticket['id'], 'questions': questions}
