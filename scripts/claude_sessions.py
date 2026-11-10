"""Read Claude Code transcripts and desktop display metadata (read only).

Transcripts live in ~/.claude/projects/<encoded cwd>/<session uuid>.jsonl and
are written by the original host. The board only reads them; it never writes
there and never reads anything else from the host's private stores except the
desktop App's per-session display metadata (title, archive flag, local id).
"""
import base64
import binascii
import json
from pathlib import Path
import re
import threading

PROJECTS_DIR = Path.home() / '.claude' / 'projects'
DESKTOP_SESSIONS_DIR = Path.home() / 'Library' / 'Application Support' / 'Claude' / 'claude-code-sessions'
UUID_RE = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')
LOCAL_ID_RE = re.compile(r'^local_[A-Za-z0-9-]{1,64}$')
IMAGE_TYPES = {'image/png', 'image/jpeg', 'image/webp', 'image/gif'}
BOARD_MARKER = '【看板追问】'
STOP_FEEDBACK = 'Stop hook feedback:\n'
HIDDEN_USER_PREFIXES = ('<task-notification>', '<local-command', '<command-name>', '<command-message>',
                        '<system-reminder>', '[Request interrupted by user', '[Image: source:')
MAX_IMAGE_BYTES = 15 * 1024 * 1024

_cache_lock = threading.Lock()
_paths = {}


def find_transcript(native_id, hint=None):
    """The host's own transcript for this session, or None."""
    if not isinstance(native_id, str) or not UUID_RE.fullmatch(native_id):
        return None
    for candidate in ([Path(hint)] if hint else []) + [_paths.get(native_id)]:
        if candidate and candidate.name == native_id + '.jsonl' and candidate.is_file():
            _paths[native_id] = candidate
            return candidate
    try:
        found = next(PROJECTS_DIR.glob('*/' + native_id + '.jsonl'), None)
    except OSError:
        found = None
    if found:
        _paths[native_id] = found
    return found


def _board_followup(text):
    """Text of a board follow-up delivered through a Stop Hook, else None."""
    if text.startswith(STOP_FEEDBACK):
        text = text[len(STOP_FEEDBACK):]
    text = text.lstrip()
    if not text.startswith(BOARD_MARKER):
        return None
    return text[len(BOARD_MARKER):].lstrip('\n')


def _human(record):
    """True for a user line from the person, not host plumbing.

    Desktop sessions mark these origin.kind == 'human'; `claude -p` writes no
    origin at all (turnOrigin 'sdk'). Other origins (channels, host-injected
    notices) and meta lines are never the person's words.
    """
    if record.get('isSidechain') or record.get('type') != 'user' or record.get('isMeta'):
        return False
    return (record.get('origin') or {}).get('kind') in {None, 'human'}


def _person_prompt(record):
    """A human line that actually carries prompt text or an image (not a tool result)."""
    if not _human(record):
        return False
    content = (record.get('message') or {}).get('content')
    if isinstance(content, str):
        return bool(content.strip()) and not content.strip().startswith(HIDDEN_USER_PREFIXES)
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        if part.get('type') == 'image':
            return True
        if part.get('type') == 'text' and isinstance(part.get('text'), str):
            value = part['text'].strip()
            if value and not value.startswith(HIDDEN_USER_PREFIXES):
                return True
    return False


def parse_line(record):
    """Map one transcript line to a board message dict, or None.

    Returned images are (part_index, media_type) pairs; the caller assigns URLs.
    """
    if not isinstance(record, dict) or record.get('isSidechain'):
        return None
    kind = record.get('type')
    message = record.get('message')
    if kind not in {'user', 'assistant'} or not isinstance(message, dict):
        return None
    content = message.get('content')
    timestamp = record.get('timestamp')
    if kind == 'assistant':
        parts = content if isinstance(content, list) else []
        texts = [p['text'].strip() for p in parts if isinstance(p, dict) and p.get('type') == 'text'
                 and isinstance(p.get('text'), str) and p['text'].strip()]
        if not texts:
            return None
        return {'role': 'assistant', 'text': '\n\n'.join(texts), 'timestamp': timestamp, 'images': [],
                'board': False, 'message_id': message.get('id')}
    # user lines
    if isinstance(content, str):
        parts = [{'type': 'text', 'text': content}]
    elif isinstance(content, list):
        parts = content
    else:
        return None
    texts, images, board = [], [], False
    for index, part in enumerate(parts):
        if not isinstance(part, dict):
            continue
        if part.get('type') == 'text' and isinstance(part.get('text'), str):
            value = part['text'].strip()
            followup = _board_followup(value) if record.get('isMeta') else None
            if followup is not None:
                texts.append(followup)
                board = True
            elif _human(record) and value and not value.startswith(HIDDEN_USER_PREFIXES):
                texts.append(value)
        elif part.get('type') == 'image' and _human(record):
            source = part.get('source') or {}
            if source.get('type') == 'base64' and source.get('media_type') in IMAGE_TYPES:
                images.append((index, source['media_type']))
    if not texts and not images:
        return None
    return {'role': 'user', 'text': '\n\n'.join(texts), 'timestamp': timestamp, 'images': images,
            'board': board, 'message_id': None}


def read_messages(path, offset=0):
    """Parse complete lines from offset. Returns (messages, new_offset).

    Each message carries 'line' = (byte offset, byte length) so images can be
    read back lazily without holding base64 payloads in memory.
    """
    messages = []
    try:
        size = path.stat().st_size
        if size < offset:
            offset = 0
        if size == offset:
            return messages, offset
        with path.open('rb') as stream:
            stream.seek(offset)
            data = stream.read()
    except OSError:
        return messages, offset
    last_newline = data.rfind(b'\n')
    if last_newline < 0:
        return messages, offset
    position = offset
    for raw in data[:last_newline + 1].splitlines(keepends=True):
        start = position
        position += len(raw)
        try:
            record = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        item = parse_line(record)
        if item:
            item['line'] = (start, len(raw))
            messages.append(item)
    return messages, offset + last_newline + 1


def with_phases(messages):
    """Last assistant text before the next user message is the final answer."""
    result = []
    for index, item in enumerate(messages):
        item = dict(item)
        if item['role'] == 'assistant':
            following = next((m['role'] for m in messages[index + 1:]), None)
            item['phase'] = 'final_answer' if following in {None, 'user'} else 'commentary'
        else:
            item['phase'] = None
        result.append(item)
    return result


def read_image(path, line, part_index):
    """(media_type, bytes) for one image block of one transcript line, or None."""
    start, length = line
    if length > 25 * 1024 * 1024:
        return None
    try:
        with Path(path).open('rb') as stream:
            stream.seek(start)
            record = json.loads(stream.read(length))
        part = record['message']['content'][part_index]
        source = part['source']
        if part.get('type') != 'image' or source.get('type') != 'base64' or source.get('media_type') not in IMAGE_TYPES:
            return None
        raw = base64.b64decode(source['data'], validate=True)
        return (source['media_type'], raw) if len(raw) <= MAX_IMAGE_BYTES else None
    except (OSError, ValueError, KeyError, IndexError, TypeError, binascii.Error):
        return None


def turn_stats(path):
    """Model and token use of the latest turn (since the last human message).

    Tokens follow the board's Codex convention: the sum over model requests of
    input (including cache reads/writes) plus output, each request counted once.
    """
    try:
        with Path(path).open('rb') as stream:
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - 4 * 1024 * 1024))
            data = stream.read()
    except OSError:
        return {}
    lines = data.splitlines()
    if size > 4 * 1024 * 1024 and lines:
        lines = lines[1:]  # first line may be partial
    usage_by_id, model, total = {}, None, 0
    for raw in lines:
        try:
            record = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if _person_prompt(record):
            usage_by_id = {}
            continue
        if record.get('type') != 'assistant' or record.get('isSidechain'):
            continue
        message = record.get('message') or {}
        if isinstance(message.get('model'), str):
            model = message['model']
        usage = message.get('usage')
        if isinstance(usage, dict) and message.get('id'):
            usage_by_id[message['id']] = usage
    for usage in usage_by_id.values():
        for key in ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens', 'output_tokens'):
            value = usage.get(key)
            if isinstance(value, int) and value >= 0:
                total += value
    result = {}
    if model:
        result['model'] = model[:150]
    if usage_by_id:
        result['last_turn_tokens'] = total
    return result


def desktop_metadata(root=None):
    """Map Claude session UUID -> desktop display metadata. Best effort only."""
    root = Path(root) if root else DESKTOP_SESSIONS_DIR
    result = {}
    try:
        files = list(root.glob('*/*/local_*.json'))
    except OSError:
        return result
    for path in files:
        try:
            if path.stat().st_size > 2 * 1024 * 1024:
                continue
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        native, local_id = data.get('cliSessionId'), data.get('sessionId')
        if not isinstance(native, str) or not UUID_RE.fullmatch(native):
            continue
        item = {}
        if isinstance(local_id, str) and LOCAL_ID_RE.fullmatch(local_id):
            item['desktop_local_id'] = local_id
        if isinstance(data.get('title'), str) and data['title'].strip():
            item['title'] = data['title'].strip()[:500]
        if isinstance(data.get('isArchived'), bool):
            item['archived'] = data['isArchived']
        result[native] = item
    return result
