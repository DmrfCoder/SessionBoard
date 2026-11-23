"""Confirmation state for requests initiated from the standalone board.

The board's native follow-up path can bypass UserPromptSubmit, so it calls the
board_* functions directly.  PreToolUse still reads the same durable state.
"""
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import sys

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)

from tatai import identity as _board_identity, storage as _board_storage

DATA_DIR = Path(
    os.environ.get(_board_identity.ENV_DATA_DIR)
    or Path.home() / _board_identity.DATA_DIR_PARENT / _board_identity.DATA_DIR_NAME
)
SETTINGS_FILE = DATA_DIR / 'confirmation-settings.json'
PENDING_FILE = DATA_DIR / 'confirmation-pending.json'
LOCK_FILE = DATA_DIR / '.confirmation.lock'
_INITIAL_SETTINGS_FILE = SETTINGS_FILE
_INITIAL_PENDING_FILE = PENDING_FILE
CONFIRM_WORDS = {'确认', '确认执行', '按上述理解执行', '同意执行', '开始执行'}
CANCEL_WORDS = {'取消', '取消执行', '不用了', '暂不执行'}
SESSION_RE = re.compile('^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')

def _valid_session(session_id):
    return isinstance(session_id, str) and bool(SESSION_RE.fullmatch(session_id))

def _storage_target():
    cur_s = Path(SETTINGS_FILE)
    cur_p = Path(PENDING_FILE)
    if cur_s != _INITIAL_SETTINGS_FILE:
        data_dir = cur_s.parent
    elif cur_p != _INITIAL_PENDING_FILE:
        data_dir = cur_p.parent
    else:
        data_dir = Path(DATA_DIR)
    extra = {}
    if cur_s != _INITIAL_SETTINGS_FILE:
        extra['confirmation_settings'] = cur_s
    if cur_p != _INITIAL_PENDING_FILE:
        extra['confirmation_pending'] = cur_p
    return data_dir, (extra or None)

def _read(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}

def _write(path, value):
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.{secrets.token_hex(4)}')
    descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 384)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as output:
            json.dump(value, output, ensure_ascii=False)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)

def _transaction(callback):
    data_dir, extra = _storage_target()
    return _board_storage.confirmation_transaction(data_dir, callback, extra_sources=extra)

def read_enabled(session_id):
    if not _valid_session(session_id):
        return False
    data_dir, extra = _storage_target()
    return _board_storage.read_confirmation_enabled(data_dir, session_id, extra_sources=extra)

def set_enabled(session_id, enabled):
    if not _valid_session(session_id) or not isinstance(enabled, bool):
        raise ValueError('invalid confirmation setting')

    def update(settings, pending):
        if enabled:
            settings[session_id] = True
        else:
            settings.pop(session_id, None)
            pending.pop(session_id, None)
        return (enabled, True, not enabled)
    return _transaction(update)

def make_confirmation_prompt(prompt):
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError('empty request')
    return '请先理解并复述下面的用户需求，列出你打算执行的关键步骤，然后明确询问用户是否确认。本轮只复述和提问，不调用工具，不执行任务，也不修改任何文件。用户确认后，下一轮才可执行。\n\n<待确认的用户需求>\n' + prompt + '\n</待确认的用户需求>'

def begin_board_request(session_id, prompt):
    if not _valid_session(session_id) or not isinstance(prompt, str) or (not prompt.strip()):
        raise ValueError('invalid board request')

    def update(settings, pending):
        if settings.get(session_id) is not True:
            return (False, False, False)
        pending[session_id] = {'phase': 'restating', 'source': 'board', 'prompt': prompt}
        return (True, False, True)
    return _transaction(update)

def finish_board_restatement(session_id, summary=''):
    if not _valid_session(session_id):
        return False

    def update(settings, pending):
        state = pending.get(session_id) or {}
        if state.get('source') != 'board' or state.get('phase') != 'restating':
            return (False, False, False)
        state.update(phase='awaiting', summary=summary if isinstance(summary, str) else '')
        pending[session_id] = state
        return (True, False, True)
    return _transaction(update)

def approve_board_request(session_id):
    """Return the original request only if a completed restatement is pending."""
    if not _valid_session(session_id):
        return None

    def update(settings, pending):
        state = pending.get(session_id) or {}
        if settings.get(session_id) is not True or state.get('source') != 'board' or state.get('phase') != 'awaiting':
            return (None, False, False)
        state['phase'] = 'approved'
        pending[session_id] = state
        return (state.get('prompt'), False, True)
    return _transaction(update)

def cancel_board_request(session_id):
    if not _valid_session(session_id):
        return False

    def update(settings, pending):
        state = pending.get(session_id) or {}
        if state.get('source') != 'board':
            return (False, False, False)
        pending.pop(session_id, None)
        return (True, False, True)
    return _transaction(update)

def finish_board_execution(session_id):
    return cancel_board_request(session_id)

def pending_board_request(session_id):
    if not _valid_session(session_id):
        return None
    data_dir, extra = _storage_target()
    return _board_storage.read_confirmation_pending(data_dir, session_id, extra_sources=extra)


def bind_board_turn(session_id, turn_id):
    """Associate a preview with its actual host turn; never capture other turns."""
    if not _valid_session(session_id) or not isinstance(turn_id, str) or not turn_id:
        return False
    def update(settings, pending):
        state = pending.get(session_id) or {}
        if (state.get('source') != 'board' or state.get('phase') != 'restating'
                or state.get('turn_id') not in (None, turn_id)):
            return False, False, False
        state['turn_id'] = turn_id
        pending[session_id] = state
        return True, False, True
    return _transaction(update)


def should_block_tool(session_id, turn_id=None):
    state = pending_board_request(session_id)
    return bool(state and state.get('phase') == 'restating' and turn_id
                and state.get('turn_id') == turn_id)
