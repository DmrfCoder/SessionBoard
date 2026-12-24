"""Server-classified human input evidence; never infer provenance from prompt text."""
from dataclasses import dataclass
from http.server import HTTPServer
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
from uuid import uuid4

from tatai import paths

HUMAN_INPUTS_FILENAME = 'human-inputs.sqlite3'
TRUSTED_HUMAN_SOURCES = frozenset({'board', 'board_desktop', 'desktop_native'})
AUTOMATED_INPUT_ORIGINS = frozenset({
    'bridge_api', 'scheduled', 'schedule', 'workflow', 'workflow_internal', 'team', 'team_internal',
    'system', 'background', 'automation', 'script', 'local_api', 'cli_bridge',
})
EVENT_ID_RE = re.compile(r'^[A-Za-z0-9_.:-]{4,128}$')
UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')
_INSTALL_LOCK = threading.Lock()


@dataclass(frozen=True)
class InputClassification:
    input_kind: str
    source: str
    provenance_verified: bool
    principal: str | None


def _automatic(origin):
    if origin in TRUSTED_HUMAN_SOURCES or origin == 'human':
        origin = 'untrusted_origin'
    if origin in ('schedule', 'scheduled'):
        return InputClassification('scheduled', 'scheduled', False, None)
    if origin.startswith('workflow'):
        return InputClassification('workflow_internal', 'workflow', False, None)
    if origin.startswith('team'):
        return InputClassification('team_internal', 'team', False, None)
    return InputClassification('system', origin, False, None)


def classify_http_input(*, principal, payload=None, workflow=None, scheduled=False,
                        team_internal=False, background=False, desktop_board_verified=False):
    payload = payload if isinstance(payload, dict) else {}
    if workflow:
        return _automatic('workflow')
    if scheduled:
        return _automatic('scheduled')
    if team_internal or payload.get('internal_team_step'):
        return _automatic('team')
    if background or any(payload.get(k) for k in ('system_trigger', 'system_trigger_kind', 'internal_worktree_task')):
        return _automatic('background')
    origin = payload.get('input_origin')
    if isinstance(origin, str) and origin:
        cleaned = ''.join(c for c in origin if c.isprintable()).strip()[:128] or 'unknown'
        return _automatic(cleaned)
    kind = payload.get('input_kind')
    if isinstance(kind, str) and kind in {'scheduled', 'system', 'workflow_internal', 'team_internal'}:
        return _automatic(kind)
    if principal is not None and getattr(principal, 'authenticated', False) is True:
        kind = getattr(principal, 'kind', None)
        if kind == 'browser':
            return InputClassification('human', 'board_desktop' if desktop_board_verified else 'board', True,
                                       'board_desktop:local' if desktop_board_verified else 'browser:local')
        if kind == 'remote_device':
            device = getattr(principal, 'device_id', None)
            if isinstance(device, str) and device.strip():
                return InputClassification('human', 'board', True, 'remote_device:' + device)
        if kind in ('local_tool', 'share_guest'):
            return _automatic('local_api' if kind == 'local_tool' else 'share_guest')
    return _automatic('unauthenticated_api')


def _session_id(value):
    if not isinstance(value, str) or not UUID_RE.fullmatch(value.lower()):
        raise ValueError('session_id must be a UUID')
    return value.lower()


class HumanInputLedger:
    def __init__(self, path, *, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self._lock = threading.RLock()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Check the DB and SQLite's companion files before SQLite can follow them.
        for candidate in (self.path, Path(str(self.path) + '-wal'), Path(str(self.path) + '-shm')):
            try:
                info = candidate.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError('unsafe human inputs database')
        flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(self.path, flags, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError('unsafe human inputs database')
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        self._db = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute('PRAGMA journal_mode=WAL')
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS human_inputs (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                session_id TEXT NOT NULL,
                provenance_verified INTEGER NOT NULL CHECK (provenance_verified = 1),
                input_kind TEXT NOT NULL CHECK (input_kind = 'human'),
                source TEXT NOT NULL CHECK (source IN ('board', 'board_desktop', 'desktop_native')),
                principal TEXT NOT NULL, text TEXT NOT NULL, created_at REAL NOT NULL,
                turn_id TEXT, dedupe_key TEXT
            );
            CREATE INDEX IF NOT EXISTS human_inputs_session_seq ON human_inputs(session_id, seq ASC);
            CREATE UNIQUE INDEX IF NOT EXISTS human_inputs_dedupe ON human_inputs(session_id, dedupe_key)
                WHERE dedupe_key IS NOT NULL;
        """)
        self._db.commit()

    @staticmethod
    def _event(row):
        event = {k: row[k] for k in ('event_id', 'session_id', 'provenance_verified', 'input_kind',
                                    'source', 'principal', 'text', 'created_at', 'turn_id')}
        event['provenance_verified'] = True
        return event

    def record(self, *, session_id, source, principal, text, created_at=None, turn_id=None,
               dedupe_key=None, provenance_verified=True, input_kind='human'):
        sid = _session_id(session_id)
        if provenance_verified is not True or input_kind != 'human' or source not in TRUSTED_HUMAN_SOURCES:
            raise ValueError('untrusted human input')
        if not isinstance(principal, str) or not principal.strip():
            raise ValueError('principal is required')
        if not isinstance(text, str) or not text.strip():
            raise ValueError('text is required')
        timestamp = self.clock() if created_at is None else created_at
        if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)) or not math.isfinite(timestamp):
            raise ValueError('created_at must be Unix seconds')
        for value in (turn_id, dedupe_key):
            if value is not None and not isinstance(value, str):
                raise ValueError('turn_id and dedupe_key must be strings')
        event_id = 'hin_' + uuid4().hex
        with self._lock, self._db:
            self._db.execute("""INSERT INTO human_inputs
                (event_id, session_id, provenance_verified, input_kind, source, principal, text, created_at, turn_id, dedupe_key)
                VALUES (?, ?, 1, 'human', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, dedupe_key) WHERE dedupe_key IS NOT NULL DO NOTHING""",
                (event_id, sid, source, principal, text, float(timestamp), turn_id, dedupe_key))
            if dedupe_key is not None:
                row = self._db.execute('SELECT * FROM human_inputs WHERE session_id=? AND dedupe_key=?',
                                       (sid, dedupe_key)).fetchone()
            else:
                row = self._db.execute('SELECT * FROM human_inputs WHERE event_id=?', (event_id,)).fetchone()
            return self._event(row)

    def list_events(self, session_id, *, after_event_id=None, limit=200):
        sid = _session_id(session_id)
        if type(limit) is not int or limit < 1:
            raise ValueError('limit must be positive')
        if after_event_id is not None and (not isinstance(after_event_id, str) or not EVENT_ID_RE.fullmatch(after_event_id)):
            raise ValueError('invalid after_event_id')
        with self._lock:
            seq = 0
            if after_event_id is not None:
                anchor = self._db.execute('SELECT seq FROM human_inputs WHERE session_id=? AND event_id=?',
                                          (sid, after_event_id)).fetchone()
                if anchor is None:
                    return []
                seq = anchor['seq']
            rows = self._db.execute('SELECT * FROM human_inputs WHERE session_id=? AND seq>? ORDER BY seq ASC LIMIT ?',
                                    (sid, seq, min(limit, 1000))).fetchall()
            return [self._event(row) for row in rows]

    def close(self):
        with self._lock:
            self._db.close()


def board_human_inputs(board):
    with _INSTALL_LOCK:
        existing = getattr(board, 'human_inputs', None)
        if existing is not None:
            return existing
        data_dir = getattr(board, 'data_dir', None)
        if not isinstance(board, HTTPServer) and not data_dir:
            return None
        ledger = HumanInputLedger(Path(data_dir or paths.DATA_DIR) / HUMAN_INPUTS_FILENAME)
        board.human_inputs = ledger
        return ledger
