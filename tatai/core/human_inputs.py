"""Server-classified human input evidence; never infer provenance from prompt text."""
from dataclasses import dataclass
from http.server import HTTPServer
from pathlib import Path
import re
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
    return InputClassification('bridge_api' if origin == 'bridge_api' else 'system', origin, False, None)


def classify_http_input(*, principal, payload=None, workflow=None, scheduled=False,
                        team_internal=False, background=False, desktop_board_verified=False):
    payload = payload if isinstance(payload, dict) else {}
    if workflow is not None:
        return _automatic('workflow')
    if scheduled:
        return _automatic('scheduled')
    if team_internal or payload.get('internal_team_step'):
        return _automatic('team')
    if background or any(payload.get(k) for k in ('system_trigger', 'system_trigger_kind', 'internal_worktree_task')):
        return _automatic('background')
    origin = payload.get('input_origin') if 'input_origin' in payload else payload.get('source')
    if 'input_origin' in payload or 'source' in payload:
        if not isinstance(origin, str) or not origin.strip():
            return _automatic('untrusted_origin')
        cleaned = ''.join(c for c in origin if c.isprintable()).strip().lower()[:128]
        if cleaned not in {'board', 'board_desktop'}:
            return _automatic(cleaned or 'untrusted_origin')
        if principal is None or getattr(principal, 'authenticated', False) is not True or getattr(principal, 'kind', None) not in {'browser', 'remote_device'}:
            return _automatic(cleaned)
        desktop_board_verified = cleaned == 'board_desktop'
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
    """Compatibility facade over the sole board-state.sqlite3 evidence table."""
    def __init__(self, path, *, clock=time.time):
        self.path = Path(path)
        if self.path.is_symlink():
            raise ValueError('unsafe ledger path')
        self.data_dir = self.path.parent if self.path.suffix else self.path
        self.clock = clock
        self._lock = threading.RLock()

    def record(self, *, session_id, source, principal, text, created_at=None, turn_id=None,
               dedupe_key=None, provenance_verified=True, input_kind='human'):
        from tatai import storage
        sid = _session_id(session_id)
        if provenance_verified is not True or input_kind != 'human' or source not in TRUSTED_HUMAN_SOURCES:
            raise ValueError('untrusted human input')
        if not isinstance(principal, str) or not principal.strip():
            raise ValueError('principal is required')
        if not isinstance(text, str) or not text.strip():
            raise ValueError('text is required')
        return storage.record_human_input_event(self.data_dir, session_id=sid,
            request_id=dedupe_key if dedupe_key is not None else 'hin_' + uuid4().hex,
            source=source, principal=principal, text=text,
            event_ts=self.clock() if created_at is None else created_at, turn_id=turn_id)

    def list_events(self, session_id, *, after_event_id=None, limit=200):
        from tatai import storage
        sid = _session_id(session_id)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('invalid limit')
        if after_event_id and (not isinstance(after_event_id, str) or not EVENT_ID_RE.fullmatch(after_event_id)):
            raise ValueError('invalid cursor')
        return storage.list_human_input_events(self.data_dir, sid, after_event_id=after_event_id or None, limit=limit)

    def close(self):
        pass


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
