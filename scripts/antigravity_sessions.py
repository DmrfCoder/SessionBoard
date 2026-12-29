"""Read Google Antigravity transcripts and workspace project metadata (read only).

Transcripts live in ~/.gemini/<antigravity|antigravity-ide|antigravity-cli>/brain/<uuid>/.system_generated/logs/
as `transcript.jsonl` and `transcript_full.jsonl` (untruncated). The board only
reads them; it never writes into host brain directories.
"""
import copy
from collections import OrderedDict, deque
from collections.abc import KeysView
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
import errno
from functools import lru_cache
from itertools import islice
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
from urllib.parse import quote, unquote, urlsplit

from antigravity_followups import BOARD_MARKER, BOARD_QUESTION_GUIDANCE
from antigravity_hook_dispatch import (
    ANNOTATION_ARCHIVED_RE,
    ANNOTATION_TITLE_RE,
    APP_DIRS,
    USER_REQUEST_RE,
    allowed_brain_roots,
    annotation_info,
    clean_user_input,
)
from observed_sessions import clean_model_name, is_ignored_background_session
from tatai.core.prompts import clean_automatic_title, strip_prompt_prefixes
from tatai.storage.wal_keeper import db_and_wal_signature

GEMINI_HOME = Path.home() / '.gemini'
PROJECTS_CONFIG_DIR = GEMINI_HOME / 'config' / 'projects'
UUID_RE = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')
BOARD_REQUEST_RE = re.compile(r'<session-board-request>([A-Za-z0-9_-]{8,100})</session-board-request>')
BOARD_INTERACTION_RE = re.compile(r'^\s*<session-board-interaction>.*?</session-board-interaction>\n?', re.DOTALL)
AUTO_NUDGE_TAG = '<session-board-auto-nudge>'
BOARD_QUESTION_ANSWER_MARKER = '用户在会话看板已回答你的提问'
BOARD_QUESTION_ANSWER_PREFIX_RE = re.compile(
    r'^(?:Encountered error in step execution:\s*)?tool call denied by pre-tool hook:\s*'
    + re.escape(BOARD_QUESTION_ANSWER_MARKER)
)
STEP_META_LINE_RE = re.compile(r'^(?:Created|Completed) At:\s*')
DESKTOP_ANSWER_LINE_RE = re.compile(r'^A(\d+):\s*(.*)$')
PROMISED_QUESTION_CARD_RE = re.compile(
    r'(?:请|先|待你)[^。\n]{0,36}(?:问题卡片|提问卡片|下方卡片|选项卡片)'
    r'|在(?:下方)?(?:问题卡片|提问卡片|下方卡片|选项卡片)[^。\n]{0,24}(?:确认|选择|作答|勾选|拍板)'
    r'|请(?:在下方)?[^。\n]{0,45}(?:确认|选择|拍板)[^。\n]{0,36}(?:细节|细节点|问题|选项|方案|事项)[：:]\s*$'
)
_MEANINGFUL_STEP_TYPES = frozenset({'PLANNER_RESPONSE', 'USER_INPUT', 'SYSTEM_MESSAGE', 'GENERIC', 'ERROR_MESSAGE'})
SYSTEM_WRAPPER_RE = re.compile(r'(?:^|\n)<SYSTEM_MESSAGE>\s*\n(.*?)\n?\s*</SYSTEM_MESSAGE>', re.DOTALL)
SYSTEM_RESTART_NOTICE_RE = re.compile(
    r'^\[Message\][^\n]*?\bsender=system\b[^\n]*?\bcontent='
    r'\[Notice\] All your background tasks have been stopped due to server restart\b'
)
WORKFLOW_TRIGGER_RE = re.compile(
    r'<larkai-antigravity-native(?P<attrs>\s[^>]*)?>\s*(?P<body>.*?)</larkai-antigravity-native>',
    re.DOTALL,
)
WORKFLOW_REQUEST_ID_RE = re.compile(r'''\srequest(?:[-_]id)?\s*=\s*(["'])([^"']+)\1''')
MESSAGE_HEADER_RE = re.compile(r'^\[Message\][^\n]*?\bcontent=')
BOARD_IMAGES_SUFFIX_RE = re.compile(r'\n\n<codex-board-images>\n.*?\n</codex-board-images>\s*$', re.DOTALL)
ANNOTATION_VIEW_TIME_RE = re.compile(
    r'last_user_view_time\s*:\s*\{\s*seconds\s*:\s*(\d+)(?:\s+nanos\s*:\s*(\d+))?\s*\}'
)
IMAGE_TYPES = {
    'image/png': lambda data: data.startswith(b'\x89PNG\r\n\x1a\n'),
    'image/jpeg': lambda data: data.startswith(b'\xff\xd8\xff'),
    'image/webp': lambda data: data.startswith(b'RIFF') and data[8:12] == b'WEBP',
    'image/gif': lambda data: data.startswith((b'GIF87a', b'GIF89a')),
}


def _normalize_image_mime(mime_type):
    if not isinstance(mime_type, str):
        return ''
    cleaned = mime_type.split(';', 1)[0].strip().lower()
    if cleaned == 'image/jpg':
        return 'image/jpeg'
    return cleaned


def _detect_image_mime(data, declared_mime=None):
    """Verify bytes are a supported image and return their true MIME type.

    Antigravity Desktop occasionally records `mime_type: "image/png"` in transcripts
    even when it persists a JPEG `.jpg` under `.user_uploaded/`. Sniffing against the
    allowlisted image magic bytes ensures valid images load while still rejecting
    non-image files.
    """
    if not isinstance(data, (bytes, bytearray)) or not data:
        return None
    norm = _normalize_image_mime(declared_mime)
    preferred = IMAGE_TYPES.get(norm)
    if preferred is not None and preferred(data):
        return norm
    for candidate_mime, validator in IMAGE_TYPES.items():
        if validator(data):
            return candidate_mime
    return None
MAX_IMAGE_BYTES = 15 * 1024 * 1024
TEMPORARY_ROOTS = ('/tmp/', '/private/tmp/', '/var/folders/', '/private/var/folders/')
BACKGROUND_TASK_RE = re.compile(r'background task with task id:\s*([0-9a-fA-F-]+/task-\d+)')
BACKGROUND_TASK_LOG_RE = re.compile(r'Task logs are available at:\s*`?(file://[^\s`]+)', re.IGNORECASE)
TEAM_HANDOFF_RE = re.compile(r'<tower-(?:delegate|verdict)\b', re.IGNORECASE)
TIMER_DESC_RE = re.compile(r'Task Description:\s*Timer:\s*((?:\d+(?:\.\d+)?\s*(?:ms|h|m|s)\s*)+)', re.IGNORECASE)
_DURATION_PART_RE = re.compile(r'(\d+(?:\.\d+)?)\s*(ms|h|m|s)', re.IGNORECASE)
CRON_DESC_RE = re.compile(r'Task Description:\s*Cron:', re.IGNORECASE)
TASK_MSG_HEADER_RE = re.compile(r'^\[Message\][^\n]*?\bsender=([0-9a-fA-F-]+/task-\d+)\b[^\n]*?\bcontent=')
TASK_MSG_ID_RE = re.compile(r'^Task id "([0-9a-fA-F-]+/task-\d+)"[:\s]*', re.IGNORECASE)
TASK_HEARTBEAT_RE = re.compile(r'^(?:Background command\s+)?(?:is\s+)?still running after\b', re.IGNORECASE)
TASK_TERMINAL_RE = re.compile(
    r'^(?:Background command\s+)?(?:(?:has|was)\s+)?'
    r'(?:finished|completed|exited|failed|cancelled|canceled|terminated|killed)\b',
    re.IGNORECASE,
)
NO_BG_TASKS_RE = re.compile(
    r'^(?:No background tasks are currently running|You have 0 background task\(s\) currently running)\b',
    re.IGNORECASE,
)
MANAGE_TASK_LIST_RE = re.compile(
    r'^You have\s+(\d+)\s+background task\(s\)\s+currently running:\s*(\[.*)',
    re.DOTALL | re.IGNORECASE,
)
SUBAGENT_ERROR_STOPPED_RE = re.compile(
    r'with id "([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"\s+'
    r'encountered an error and has either stopped or failed to start execution',
    re.IGNORECASE,
)
_BG_TASK_TAIL_BYTES = 512 * 1024
_BG_TASK_MAX_AGE_SECONDS = 7200

_PATHS_CACHE_MAX = 2048
_UNARCHIVED_BG_IDS_MAX = 512
_paths = OrderedDict()
_annotation_cache = OrderedDict()
_ANNOTATION_CACHE_MAX = 2048
_unarchived_bg_ids = OrderedDict()
_desktop_question_cache = OrderedDict()
_answered_desktop_question_cache = OrderedDict()
_DESKTOP_QUESTION_CACHE_MAX = 1024
_background_task_cache = OrderedDict()
_BACKGROUND_TASK_CACHE_MAX = 2048
_root_turn_ctx_cache = OrderedDict()
_ROOT_TURN_CTX_CACHE_MAX = 1024
_subagent_step_cache = OrderedDict()
_SUBAGENT_STEP_CACHE_MAX = 1024
_SUBAGENT_STEP_TAIL_BYTES = 48 * 1024
_subagent_parent_cache = OrderedDict()
_SUBAGENT_PARENT_CACHE_TTL = 10.0
_SUBAGENT_PARENT_CACHE_MAX = 1024
_first_title_cache = OrderedDict()
_first_timestamp_cache = OrderedDict()
_subagent_transcript_cache = OrderedDict()
_tail_inspect_cache = OrderedDict()
_turn_metrics_cache = OrderedDict()
_transcript_meta_by_path = OrderedDict()
_FILE_META_CACHE_MAX = 2048
_TRANSCRIPT_META_CACHE_MAX = 2048
_DISCOVERY_INDICES_MAX = 16
_discovery_indices = OrderedDict()
_discovery_indices_lock = threading.Lock()
_lock = threading.Lock()


def _lru_get(cache, key):
    if key in cache:
        if hasattr(cache, 'move_to_end'):
            cache.move_to_end(key)
        else:
            cache[key] = cache.pop(key)
        return True, cache[key]
    return False, None


def _lru_set(cache, key, value, max_size):
    cache.pop(key, None)
    cache[key] = value
    while len(cache) > max_size:
        cache.pop(next(iter(cache)))


def cache_stats():
    """Snapshot cache entry counts without exposing mutable cache contents."""
    with _lock:
        result = {name.lstrip('_'): len(value) for name, value in globals().items()
                  if isinstance(value, OrderedDict) and name != '_discovery_indices'}
    with _discovery_indices_lock:
        result['discovery_indices'] = len(_discovery_indices)
    return result


def _path_stamp(path):
    try:
        st = os.stat(str(path))
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _preferred_transcript_with_stat(logs_dir):
    """Return `(chosen_path, os.stat_result)` for `logs_dir` in 1-2 `os.stat()` calls."""
    if logs_dir is None:
        return None, None
    logs = Path(logs_dir)
    for name in ('transcript_full.jsonl', 'transcript.jsonl'):
        candidate = logs / name
        try:
            st = os.stat(str(candidate))
        except OSError as exc:
            if exc.errno == errno.ENOTDIR:
                return None, None
            continue
        if stat.S_ISREG(st.st_mode):
            return candidate, st
    return None, None


def drain_unarchived_background_ids():
    """Return and clear native UUIDs of ignored background conversations not yet marked archived."""
    with _lock:
        if not _unarchived_bg_ids:
            return []
        items = list(_unarchived_bg_ids)
        _unarchived_bg_ids.clear()
        return items


def preferred_transcript(path):
    """Prefer untruncated transcript_full.jsonl alongside transcript.jsonl when present."""
    if path is None:
        return None
    path = Path(path)
    if path.name == 'transcript.jsonl':
        full = path.with_name('transcript_full.jsonl')
        if full.is_file():
            return full
    return path if path.is_file() else None


def find_transcript(native_id, hint=None, gemini_home=None):
    """Locate the host's own transcript for this conversation UUID, or None."""
    if not isinstance(native_id, str) or not UUID_RE.fullmatch(native_id):
        return None
    base = Path(gemini_home) if gemini_home else GEMINI_HOME
    candidates = []
    if hint:
        candidates.append(Path(hint).expanduser())
    with _lock:
        cached = _lru_get(_paths, native_id)[1]
    if cached:
        candidates.append(cached)
    for app in APP_DIRS:
        logs = base / app / 'brain' / native_id / '.system_generated' / 'logs'
        candidates.append(logs / 'transcript_full.jsonl')
        candidates.append(logs / 'transcript.jsonl')
    for candidate in candidates:
        chosen = preferred_transcript(candidate)
        if chosen is not None:
            with _lock:
                _lru_set(_paths, native_id, chosen, _PATHS_CACHE_MAX)
            return chosen
    return None


def known_transcript(native_id, hint=None):
    """Fast path for list refreshes without scanning directories unless cached/hinted."""
    if not isinstance(native_id, str) or not UUID_RE.fullmatch(native_id):
        return None
    with _lock:
        cached = _lru_get(_paths, native_id)[1]
    for candidate in ([Path(hint).expanduser()] if hint else []) + ([cached] if cached else []):
        chosen = preferred_transcript(candidate)
        if chosen is not None:
            return chosen
    return None


def _decode_arg(value):
    """Unwrap JSON-encoded scalar/container argument values in Antigravity transcripts."""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if text == 'true':
        return True
    if text == 'false':
        return False
    if len(text) >= 2 and ((text[0] == '"' and text[-1] == '"')
                           or (text[0] == '[' and text[-1] == ']')
                           or (text[0] == '{' and text[-1] == '}')):
        try:
            return json.loads(text)
        except ValueError:
            pass
    return value


def _summarize_one_tool(call):
    if not isinstance(call, dict) or not isinstance(call.get('name'), str):
        return ''
    name = call['name']
    args = call.get('args') if isinstance(call.get('args'), dict) else {}
    detail = ''
    if name == 'ask_question':
        questions = _decode_arg(args.get('questions'))
        if isinstance(questions, list) and questions:
            first = questions[0].get('question') if isinstance(questions[0], dict) else ''
            if isinstance(first, str) and first.strip():
                suffix = f'（共 {len(questions)} 题）' if len(questions) > 1 else ''
                detail = first.strip()[:72] + suffix
    elif name == 'invoke_subagent':
        sub_type = _decode_arg(args.get('TypeName'))
        role = _decode_arg(args.get('Role'))
        bits = [x.strip() for x in (sub_type, role) if isinstance(x, str) and x.strip()]
        detail = ' · '.join(bits)[:80]
    elif name == 'send_message':
        msg = _decode_arg(args.get('Message'))
        if isinstance(msg, str) and msg.strip():
            detail = msg.strip().splitlines()[0][:72]
    elif name in {'manage_task', 'manage_subagents'}:
        action = _decode_arg(args.get('Action'))
        if isinstance(action, str) and action.strip():
            detail = action.strip()[:40]
    elif name == 'swarm':
        action = _decode_arg(args.get('action'))
        target = _decode_arg(args.get('name') or args.get('title'))
        bits = [x.strip() for x in (action, target) if isinstance(x, str) and x.strip()]
        detail = ' '.join(bits)[:60]
    elif name == 'schedule':
        prompt = _decode_arg(args.get('Prompt'))
        if isinstance(prompt, str) and prompt.strip():
            detail = prompt.strip().splitlines()[0][:72]
    elif name == 'search_marketplace':
        queries = _decode_arg(args.get('queries'))
        if isinstance(queries, list):
            detail = ', '.join(str(q).strip() for q in queries[:3] if str(q).strip())[:72]
    if not detail:
        for key in ('toolSummary', 'Path', 'AbsolutePath', 'TargetFile', 'DirectoryPath', 'SearchPath', 'query', 'Url'):
            val = _decode_arg(args.get(key))
            if isinstance(val, str) and val.strip():
                detail = Path(val).name if key in {'Path', 'AbsolutePath', 'TargetFile'} and '/' in val else val.strip()
                break
    if not detail:
        cmd = _decode_arg(args.get('CommandLine') or args.get('command'))
        if isinstance(cmd, str) and cmd.strip():
            detail = cmd.strip().splitlines()[0][:80]
    return f'调用 `{name}`' + (f'：{detail[:80]}' if detail else '')


def _summarize_tool_calls(tool_calls):
    """Compact, deduplicated one-line progress note for tool-only planner steps."""
    if not isinstance(tool_calls, list) or not tool_calls:
        return ''
    counts = {}
    order = []
    for call in tool_calls:
        summary = _summarize_one_tool(call)
        if not summary:
            continue
        if summary not in counts:
            counts[summary] = 0
            order.append(summary)
        counts[summary] += 1
    parts = [f'{item} ×{counts[item]}' if counts[item] > 1 else item for item in order[:6]]
    if len(order) > 6:
        parts.append(f'另有 {len(order) - 6} 项调用')
    return ' · '.join(parts)


def _clean_single_line(text, limit=100):
    if not isinstance(text, str):
        return ''
    first = next((line.strip() for line in text.splitlines() if line.strip()), '')
    compact = ' '.join(first.split())
    if len(compact) <= limit:
        return compact
    return compact[:limit - 1].rstrip() + '…'


def summarize_tool_activity(tool_name, tool_args=None):
    """Format a concise plain-text 1-line summary (<= 100 chars) for a live tool call."""
    if not isinstance(tool_name, str) or not tool_name.strip():
        return ''
    raw = _summarize_one_tool({
        'name': tool_name.strip(),
        'args': tool_args if isinstance(tool_args, dict) else {},
    })
    if not raw:
        return ''
    return _clean_single_line(raw.replace('`', ''), 100)


def _is_monitor_agent(name):
    """Return True for Swarm's standing `monitor` watchdog worker."""
    if not isinstance(name, str):
        return False
    low = name.strip().lower()
    return low == 'monitor' or low.startswith('monitor-')


def extract_board_followup(raw_content, request_id=None):
    """Extract a board-delivered follow-up from a SYSTEM_MESSAGE or USER_INPUT step."""
    if not isinstance(raw_content, str) or BOARD_MARKER not in raw_content:
        return None, None
    candidates = []
    wrappers = [m.group(1).strip() for m in SYSTEM_WRAPPER_RE.finditer(raw_content)]
    if wrappers:
        prioritized = [w for w in wrappers if BOARD_MARKER in w]
        candidates.extend(prioritized or wrappers[:1])
    user_match = USER_REQUEST_RE.search(raw_content)
    if user_match:
        candidates.append(user_match.group(1).strip())
    cleaned = clean_user_input(raw_content)
    if cleaned:
        candidates.append(cleaned.strip())
    candidates.append(raw_content.strip())

    seen = set()
    for candidate in candidates:
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        body = candidate
        header = MESSAGE_HEADER_RE.match(body)
        if header:
            body = body[header.end():].lstrip()
        if not body.startswith(BOARD_MARKER):
            continue
        rest = body[len(BOARD_MARKER):]
        envelope = re.match(r'\n<session-board-request>([A-Za-z0-9_-]{8,100})</session-board-request>\n', rest)
        found_id = envelope.group(1) if envelope else None
        if request_id is not None and found_id != request_id:
            return None, None
        if envelope:
            text = BOARD_INTERACTION_RE.sub('', rest[envelope.end():], count=1)
        else:
            text = rest.lstrip('\n')
        return text.strip(), found_id
    return None, None


def extract_workflow_trigger(raw_content):
    if not isinstance(raw_content, str):
        return None, None
    match = WORKFLOW_TRIGGER_RE.search(raw_content)
    if match is None or not match['body'].strip():
        return None, None
    request = WORKFLOW_REQUEST_ID_RE.search(match['attrs'] or '')
    return match['body'].strip(), request.group(2) if request else None


def _is_auto_nudge_content(raw):
    return isinstance(raw, str) and AUTO_NUDGE_TAG in raw


def promised_uncalled_question_card(text):
    """Return True when the tail of an assistant reply directs the user to confirm/choose in a question card."""
    if not isinstance(text, str):
        return False
    tail = text.strip()[-360:]
    if not tail:
        return False
    return bool(PROMISED_QUESTION_CARD_RE.search(tail))


def _record_board_followup(record, request_id=None):
    """Extract a board follow-up from either a SYSTEM_MESSAGE or USER_INPUT step."""
    if not isinstance(record, dict) or record.get('type') not in {'SYSTEM_MESSAGE', 'USER_INPUT'}:
        return None, None
    raw = record.get('content')
    followup, req_id = extract_board_followup(raw, request_id=request_id)
    if followup is not None:
        return followup, req_id
    if record.get('type') == 'USER_INPUT':
        cleaned = clean_user_input(raw) or ''
        if cleaned:
            return extract_board_followup(cleaned, request_id=request_id)
    return None, None


def _record_has_board_initiation(record):
    if not isinstance(record, dict) or record.get('type') not in {'USER_INPUT', 'SYSTEM_MESSAGE'}:
        return False
    content = record.get('content')
    if isinstance(content, str):
        if content.lstrip().startswith('【看板新会话】') or BOARD_REQUEST_RE.search(content):
            return True
        _, opening, team_context = content.partition('<tower-team-context>')
        if opening and ('</tower-team-context>' in team_context or '<tower-archive-policy>' in team_context):
            return True
    followup, request_id = _record_board_followup(record)
    return followup is not None or bool(request_id)


def _clean_board_title(text):
    """Strip board relay/workspace wrappers so board-created sessions get a clean title."""
    if not isinstance(text, str):
        return None
    body = clean_automatic_title(text)
    opening = '<待确认的用户需求>\n'
    closing = '\n</待确认的用户需求>'
    if body.startswith('请先理解并复述下面的用户需求') and opening in body and body.endswith(closing):
        body = strip_prompt_prefixes(body.split(opening, 1)[1][:-len(closing)]).strip()
    quote_header = '用户新问题：\n'
    quote_sep = '\n\n引用消息（JSON 数据）：\n'
    if body.startswith('请回答下面的用户新问题。') and quote_header in body and quote_sep in body:
        body = body.split(quote_header, 1)[1].rsplit(quote_sep, 1)[0].strip()
    had_images = '<codex-board-images>' in body
    body = BOARD_IMAGES_SUFFIX_RE.sub('', body).strip()
    for line in body.splitlines():
        clean = line.strip()
        if clean:
            return clean[:120]
    return '查看图片' if had_images else None


def _calls_ask_question(tool_calls):
    if not isinstance(tool_calls, list):
        return False
    return any(isinstance(call, dict) and call.get('name') == 'ask_question' for call in tool_calls)


def _ask_question_texts(tool_calls):
    if not isinstance(tool_calls, list):
        return []
    for call in tool_calls:
        if not isinstance(call, dict) or call.get('name') != 'ask_question':
            continue
        args = _decode_arg(call.get('args'))
        if not isinstance(args, dict):
            continue
        questions = _parse_ask_question_list(args.get('questions'))
        if questions:
            return [q['question'].strip() for q in questions]
    return []


def _split_board_answer_bullet(entry, pending_questions=None):
    """Split `<question>：<answer>` from a `- ` bullet line in a board question answer."""
    if isinstance(pending_questions, list) and pending_questions:
        ordered = sorted(
            (q.strip() for q in pending_questions if isinstance(q, str) and q.strip()),
            key=len,
            reverse=True,
        )
        for q in ordered:
            prefix = q + '：'
            if entry.startswith(prefix):
                return q, entry[len(prefix):]
            prefix_ascii = q + ': '
            if entry.startswith(prefix_ascii):
                return q, entry[len(prefix_ascii):]
    if '？：' in entry:
        left, right = entry.split('？：', 1)
        return left + '？', right
    if '?: ' in entry:
        left, right = entry.split('?: ', 1)
        return left + '?', right
    if '?：' in entry:
        left, right = entry.split('?：', 1)
        return left + '?', right
    if '：：' in entry:
        left, right = entry.split('：：', 1)
        return left, right
    if '：' in entry:
        left, right = entry.split('：', 1)
        return left, right
    if ': ' in entry:
        left, right = entry.split(': ', 1)
        return left, right
    return None, None


def _parse_board_question_answer(content, pending_questions=None, *, record=None):
    if isinstance(record, dict) and record.get('status') != 'ERROR':
        return None
    if not isinstance(content, str) or BOARD_QUESTION_ANSWER_MARKER not in content:
        return None
    lines = content.splitlines()
    start = 0
    while start < len(lines) and (not lines[start].strip() or STEP_META_LINE_RE.match(lines[start])):
        start += 1
    body_lines = lines[start:]
    if not body_lines or not BOARD_QUESTION_ANSWER_PREFIX_RE.match(body_lines[0]):
        return None
    pairs = []
    for line in body_lines[1:]:
        if line.startswith('- '):
            q, a = _split_board_answer_bullet(line[2:], pending_questions=pending_questions)
            if q is not None:
                pairs.append([q, a])
                continue
        if pairs:
            pairs[-1][1] += '\n' + line
    formatted = '\n\n'.join(
        f"{q.strip().rstrip('：:')}\n回答：{a.strip()}"
        for q, a in pairs
        if a.strip()
    )
    return formatted or None


def _parse_desktop_question_answer(record, pending_questions):
    if not isinstance(pending_questions, list) or not pending_questions:
        return None
    if record.get('status') == 'ERROR':
        return None
    content = record.get('content')
    if not isinstance(content, str) or not content.strip():
        return None
    lines = content.splitlines()
    start = 0
    while start < len(lines) and (not lines[start].strip() or STEP_META_LINE_RE.match(lines[start])):
        start += 1
    body_lines = lines[start:]
    if not body_lines or body_lines[0].startswith('Encountered error'):
        return None
    first_match = DESKTOP_ANSWER_LINE_RE.match(body_lines[0])
    if not first_match:
        return None
    first_idx = int(first_match.group(1))
    if first_idx < 1 or first_idx > len(pending_questions):
        return None
    entries = []
    for line in body_lines:
        match = DESKTOP_ANSWER_LINE_RE.match(line)
        if match:
            idx = int(match.group(1))
            if idx >= 1:
                entries.append([idx, match.group(2)])
                continue
        if entries:
            entries[-1][1] += '\n' + line
    chunks = []
    for idx, raw_ans in entries:
        ans = raw_ans.strip()
        if not ans:
            continue
        if 1 <= idx <= len(pending_questions) and isinstance(pending_questions[idx - 1], str) and pending_questions[idx - 1].strip():
            q = pending_questions[idx - 1].strip().rstrip('：:')
            chunks.append(f'{q}\n回答：{ans}')
        else:
            chunks.append(f'回答：{ans}')
    return '\n\n'.join(chunks) if chunks else None


def _system_error_texts(record):
    for field in ('error', 'content'):
        value = record.get(field)
        if isinstance(value, str) and value.strip():
            yield ' '.join(value.strip().split())


def _is_stream_interrupted_continue(record):
    return (
        record.get('type') == 'ERROR_MESSAGE'
        and record.get('source') == 'SYSTEM'
        and any(
            'stream was interrupted' in text and 'please continue' in text
            for text in (value.casefold() for value in _system_error_texts(record))
        )
    )


def parse_line(record, pending_questions=None):
    """Map one Antigravity transcript JSONL step to a board message dict, or None."""
    if not isinstance(record, dict):
        return None
    step_type = record.get('type')
    source = record.get('source')
    timestamp = record.get('created_at')
    if step_type == 'USER_INPUT':
        if _is_auto_nudge_content(record.get('content')):
            return None
        images = []
        for item in record.get('media') if isinstance(record.get('media'), list) else []:
            if not isinstance(item, dict):
                continue
            mime = _normalize_image_mime(item.get('mime_type') or item.get('mimeType'))
            uri = item.get('uri')
            if mime in IMAGE_TYPES and isinstance(uri, str) and uri.strip():
                images.append((uri.strip(), mime))
        followup, req_id = _record_board_followup(record)
        if followup is not None:
            item = {'role': 'user', 'text': followup, 'timestamp': timestamp, 'images': images,
                    'board': True, 'tool_only': False}
            if req_id:
                item['request_id'] = req_id
            return item
        if source != 'USER_EXPLICIT':
            return None
        text = clean_user_input(record.get('content')) or ''
        if not text and not images:
            return None
        return {'role': 'user', 'text': text, 'timestamp': timestamp, 'images': images,
                'board': False, 'tool_only': False}
    if step_type == 'SYSTEM_MESSAGE':
        if _is_auto_nudge_content(record.get('content')):
            return None
        followup, req_id = extract_board_followup(record.get('content'))
        if followup is None:
            workflow_text, req_id = extract_workflow_trigger(record.get('content'))
            if workflow_text is None:
                return None
            item = {'role': 'user', 'text': workflow_text, 'timestamp': timestamp, 'images': [],
                    'board': False, 'tool_only': False, 'workflow_trigger': True}
        else:
            item = {'role': 'user', 'text': followup, 'timestamp': timestamp, 'images': [],
                    'board': True, 'tool_only': False}
        if req_id:
            item['request_id'] = req_id
        return item
    if step_type == 'PLANNER_RESPONSE' and source == 'MODEL':
        asks_question = _calls_ask_question(record.get('tool_calls'))
        content = record.get('content')
        text = content.strip() if isinstance(content, str) else ''
        step_usage = _extract_step_usage(record)
        step_idx = record.get('step_index') if isinstance(record.get('step_index'), int) else None
        if text:
            item = {'role': 'assistant', 'text': text, 'timestamp': timestamp, 'images': [],
                    'board': False, 'tool_only': False}
            if asks_question:
                item['asks_question'] = True
            if step_usage is not None:
                item['_usage'] = step_usage
                if step_idx is not None:
                    item['_usage_key'] = step_idx
            return item
        summary = _summarize_tool_calls(record.get('tool_calls'))
        if summary:
            item = {'role': 'assistant', 'text': summary, 'timestamp': timestamp, 'images': [],
                    'board': False, 'tool_only': True}
            if asks_question:
                item['asks_question'] = True
            if step_usage is not None:
                item['_usage'] = step_usage
                if step_idx is not None:
                    item['_usage_key'] = step_idx
            return item
    if step_type == 'GENERIC':
        board_ans = _parse_board_question_answer(
            record.get('content'), pending_questions=pending_questions, record=record,
        )
        if board_ans:
            return {'role': 'user', 'text': board_ans, 'timestamp': timestamp, 'images': [],
                    'board': True, 'tool_only': False}
        desktop_ans = _parse_desktop_question_answer(record, pending_questions)
        if desktop_ans:
            return {'role': 'user', 'text': desktop_ans, 'timestamp': timestamp, 'images': [],
                    'board': False, 'tool_only': False}
        return None
    if step_type == 'ERROR_MESSAGE' and source == 'SYSTEM':
        err = next(_system_error_texts(record), '')
        if err:
            compact = err[:280]
            return {'role': 'assistant', 'text': f'系统重试/异常：{compact}', 'timestamp': timestamp,
                    'images': [], 'board': False, 'tool_only': True}
    return None


def _mark_prev_assistant_turn_end(messages, state):
    """Mark the most recent non-tool-only assistant item before a background wakeup."""
    _mark_prev_assistant(messages, state, 'turn_end')


def _mark_prev_assistant_stream_continued(messages, state):
    """Keep the preceding reply segment when the host asks the model to resume it."""
    _mark_prev_assistant(messages, state, 'stream_continued')


def _mark_prev_assistant(messages, state, flag):
    prev_items = state.get('items') if isinstance(state, dict) and isinstance(state.get('items'), list) else ()
    for bucket in (messages, prev_items):
        for prev in reversed(bucket):
            role = prev.get('role')
            if role == 'user':
                return
            if role == 'assistant' and not prev.get('tool_only'):
                prev[flag] = True
                return


def read_messages(path, offset=0, state=None, *, include_compactions=False):
    """Parse complete lines from offset. Returns (messages, new_offset)."""
    messages = []
    reset_state = (offset == 0)
    pending_questions = (
        list(state['pending_questions'])
        if (not reset_state and isinstance(state, dict) and isinstance(state.get('pending_questions'), list))
        else None
    )
    daemon_task_ids = (
        set(state['daemon_task_ids'])
        if (not reset_state and isinstance(state, dict) and isinstance(state.get('daemon_task_ids'), (set, list)))
        else set()
    )
    short_timer_ids = set(state.get('short_timer_ids', ())) if not reset_state and isinstance(state, dict) else set()
    last_step_ts = (
        float(state['last_step_ts'])
        if (not reset_state and isinstance(state, dict) and isinstance(state.get('last_step_ts'), (int, float)))
        else 0.0
    )
    last_reply_tool_less = (
        bool(state.get('last_reply_tool_less'))
        if (not reset_state and isinstance(state, dict))
        else False
    )
    previous_step_can_continue = (
        bool(state.get('previous_step_can_continue')) if not reset_state and isinstance(state, dict) else False
    )
    in_scheduled_turn = bool(state.get('in_scheduled_turn')) if not reset_state and isinstance(state, dict) else False
    pending_calls = (
        list(state['pending_calls'])
        if (not reset_state and isinstance(state, dict) and isinstance(state.get('pending_calls'), list))
        else []
    )
    generic_idx = (
        int(state.get('generic_idx') or 0)
        if (not reset_state and isinstance(state, dict))
        else 0
    )
    context = None if reset_state or state is None else state.get('compaction_context')
    pending = [] if reset_state or state is None else state.get('pending_compactions', [])
    path = Path(path)
    try:
        size = path.stat().st_size
        if size < offset:
            offset = 0
            context = None
            pending = []
            pending_questions = None
            daemon_task_ids = set()
            short_timer_ids = set()
            last_step_ts = 0.0
            last_reply_tool_less = False
            previous_step_can_continue = False
            in_scheduled_turn = False
            pending_calls = []
            generic_idx = 0
            if isinstance(state, dict):
                state['pending_questions'] = None
                state['daemon_task_ids'] = set()
                state['short_timer_ids'] = set()
                state['last_step_ts'] = 0.0
                state['last_reply_tool_less'] = False
                state['in_scheduled_turn'] = False
                state['pending_calls'] = []
                state['generic_idx'] = 0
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
        item = parse_line(record, pending_questions=pending_questions)
        if isinstance(record, dict):
            step_type = record.get('type')
            if last_reply_tool_less and previous_step_can_continue and _is_stream_interrupted_continue(record):
                _mark_prev_assistant_stream_continued(messages, state)
                last_reply_tool_less = False
            if step_type in _MEANINGFUL_STEP_TYPES:
                previous_step_can_continue = (
                    step_type == 'PLANNER_RESPONSE' and record.get('source') == 'MODEL'
                    and not record.get('tool_calls') and item is not None and not item.get('tool_only')
                )
            if step_type == 'SYSTEM_MESSAGE' and item is None:
                scheduled_wakeup = (
                    _is_scheduled_turn_wakeup(record, daemon_task_ids, short_timer_ids, last_step_ts, last_reply_tool_less)
                    or _is_system_restart_wakeup(record, last_reply_tool_less)
                )
                if scheduled_wakeup or (last_reply_tool_less and _is_background_task_wakeup(record, short_timer_ids)):
                    _mark_prev_assistant_turn_end(messages, state)
                    last_reply_tool_less = False
                    pending_questions = None
                    if scheduled_wakeup:
                        in_scheduled_turn = True
            if include_compactions:
                context, checkpoint = _observe_context(record, context, pending)
                if checkpoint is not None:
                    item = {
                        'role': 'system', 'kind': 'compaction', 'compaction_meta': checkpoint,
                        'timestamp': checkpoint['timestamp'], 'text': '上下文自动压缩', 'images': [],
                    }
            if step_type == 'PLANNER_RESPONSE' and record.get('source') == 'MODEL':
                raw_calls = record.get('tool_calls')
                pending_calls = [tc for tc in raw_calls if isinstance(tc, dict)] if isinstance(raw_calls, list) else []
                generic_idx = 0
                q_texts = _ask_question_texts(pending_calls)
                pending_questions = q_texts if q_texts else None
                if pending_calls:
                    last_reply_tool_less = False
                else:
                    content = record.get('content')
                    if isinstance(content, str) and content.strip():
                        last_reply_tool_less = True
            elif step_type == 'USER_INPUT' and not _is_auto_nudge_content(record.get('content')):
                pending_questions = None
                last_reply_tool_less = False
                in_scheduled_turn = False
            elif step_type == 'SYSTEM_MESSAGE' and item is not None and item.get('role') == 'user':
                pending_questions = None
                last_reply_tool_less = False
                in_scheduled_turn = False
            elif step_type == 'GENERIC':
                matched_call = pending_calls[generic_idx] if generic_idx < len(pending_calls) else None
                generic_idx += 1
                if item is not None and item.get('role') == 'user':
                    pending_questions = None
                    last_reply_tool_less = False
                    in_scheduled_turn = False
                content = record.get('content')
                if record.get('status') == 'RUNNING' and isinstance(content, str):
                    bg_match = BACKGROUND_TASK_RE.search(content)
                    if bg_match:
                        if matched_call is not None and matched_call.get('name') in {'run_command', 'schedule'}:
                            is_daemon_or_cron = _is_daemon_tool_call(matched_call) or _is_cron_schedule_call(matched_call)
                        else:
                            has_daemon_or_cron = any(
                                _is_daemon_tool_call(tc) or _is_cron_schedule_call(tc) for tc in pending_calls
                            )
                            has_other_bg = any(
                                tc.get('name') in {'run_command', 'schedule'}
                                and not (_is_daemon_tool_call(tc) or _is_cron_schedule_call(tc))
                                for tc in pending_calls
                            )
                            is_daemon_or_cron = has_daemon_or_cron and not has_other_bg
                        if is_daemon_or_cron or CRON_DESC_RE.search(content):
                            daemon_task_ids.add(bg_match.group(1))
                        else:
                            duration = _timer_duration_seconds(matched_call, content)
                            if duration is not None and duration < 300:
                                short_timer_ids.add(bg_match.group(1))
                elif record.get('status') == 'DONE' and isinstance(content, str):
                    allow_task_list = (
                        matched_call is None
                        or _is_manage_task_list_call(matched_call)
                        or any(_is_manage_task_list_call(tc) for tc in pending_calls)
                    )
                    if allow_task_list:
                        listed = _parse_manage_task_list_content(content)
                        if listed is not None:
                            for entry in listed:
                                tid = entry.get('taskId')
                                if isinstance(tid, str) and _is_list_entry_daemon_cron(entry):
                                    daemon_task_ids.add(tid)
            rec_ts = _parse_timestamp(record.get('created_at'))
            if rec_ts is not None and rec_ts > 0:
                last_step_ts = rec_ts
        if item:
            if in_scheduled_turn and item['role'] == 'assistant':
                item['scheduled_turn'] = True
            item['line'] = (start, len(raw))
            messages.append(item)
    if isinstance(state, dict):
        state['pending_questions'] = pending_questions
        state['daemon_task_ids'] = daemon_task_ids
        state['short_timer_ids'] = short_timer_ids
        state['last_step_ts'] = last_step_ts
        state['last_reply_tool_less'] = last_reply_tool_less
        state['previous_step_can_continue'] = previous_step_can_continue
        state['in_scheduled_turn'] = in_scheduled_turn
        state['pending_calls'] = pending_calls
        state['generic_idx'] = generic_idx
        if include_compactions:
            state['compaction_context'] = context
            state['pending_compactions'] = pending
    return messages, offset + last_newline + 1


def with_phases(messages, open_turn=False):
    """Assign commentary vs final_answer phases.

    Tool-only steps stay in commentary (collapsible process log). Formal replies
    calling `ask_question`, preceding a tool-only `ask_question`, promising a
    question card, resuming after a stream interruption, ending a turn before a background wakeup, before the next user
    message, or at turn completion are marked `final_answer`.
    """
    result = []
    for index, original in enumerate(messages):
        item = dict(original)
        tool_only = bool(item.get('tool_only'))
        if not tool_only:
            item.pop('tool_only', None)
        asks_question = bool(item.pop('asks_question', False))
        turn_end = bool(item.pop('turn_end', False))
        stream_continued = bool(item.pop('stream_continued', False))
        if item['role'] == 'assistant':
            if tool_only:
                item['phase'] = 'commentary'
            else:
                later_real = None
                followed_by_tool_ask = False
                for rest in messages[index + 1:]:
                    if rest['role'] == 'user':
                        later_real = 'user'
                        break
                    if rest['role'] == 'assistant':
                        if not rest.get('tool_only'):
                            later_real = 'assistant'
                            break
                        if rest.get('asks_question'):
                            followed_by_tool_ask = True
                is_final = (
                    asks_question
                    or followed_by_tool_ask
                    or turn_end
                    or stream_continued
                    or later_real == 'user'
                    or (later_real is None and (not open_turn or promised_uncalled_question_card(item.get('text') or '')))
                )
                item['phase'] = 'final_answer' if is_final else 'commentary'
        else:
            item['phase'] = None
        result.append(item)
    return result


def read_image(uri, mime_type, gemini_home=None):
    """Safely read an attached user media file inside Antigravity's brain directory."""
    norm_mime = _normalize_image_mime(mime_type)
    if norm_mime not in IMAGE_TYPES or not isinstance(uri, str):
        return None
    raw_path = unquote(urlsplit(uri).path) if uri.startswith('file://') else uri
    if '\x00' in raw_path:
        return None
    try:
        candidate = Path(raw_path).expanduser()
        info = candidate.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_IMAGE_BYTES:
            return None
        resolved = candidate.resolve(strict=True)
        if not any(root in resolved.parents for root in allowed_brain_roots(gemini_home)):
            return None
        data = resolved.read_bytes()
    except (OSError, RuntimeError, ValueError):
        return None
    if len(data) > MAX_IMAGE_BYTES:
        return None
    detected_mime = _detect_image_mime(data, norm_mime)
    if detected_mime is None:
        return None
    return (detected_mime, data)


def receipt_matches(path, request_id):
    """Prove this transcript recorded a board follow-up with `request_id`."""
    if not path or not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,100}', request_id):
        return False
    chosen = preferred_transcript(path) or Path(path)
    try:
        with chosen.open('rb') as stream:
            for raw in stream:
                if not raw.endswith(b'\n'):
                    break
                try:
                    record = json.loads(raw)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                text, found = _record_board_followup(record, request_id=request_id)
                if text is not None and found == request_id:
                    return True
    except OSError:
        return False
    return False


def first_board_request_id(path):
    """Return the first `<session-board-request>` id recorded near the start of a transcript."""
    chosen = preferred_transcript(path)
    if chosen is None:
        return None
    try:
        with chosen.open('rb') as stream:
            for _ in range(10):
                raw = stream.readline(256 * 1024)
                if not raw:
                    break
                try:
                    record = json.loads(raw)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                _, req_id = _record_board_followup(record)
                if req_id:
                    return req_id
    except OSError:
        return None
    return None


def first_title(path):
    """First human or board-created prompt title from a transcript."""
    chosen = preferred_transcript(path)
    if chosen is None:
        return None
    key = str(chosen)
    stamp = _path_stamp(chosen)
    if stamp is not None:
        with _lock:
            hit, meta_entry = _lru_get(_transcript_meta_by_path, key)
            if hit and meta_entry[0] == stamp:
                return meta_entry[1]['first_title']
            hit, cached = _lru_get(_first_title_cache, key)
            if hit and cached[0] == stamp:
                return cached[1]
    found = None
    try:
        with chosen.open('rb') as stream:
            for _ in range(30):
                raw = stream.readline(256 * 1024)
                if not raw:
                    break
                try:
                    record = json.loads(raw)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(record, dict):
                    continue
                followup, _ = _record_board_followup(record)
                if followup is not None:
                    title = _clean_board_title(followup)
                    if title:
                        found = title
                        break
                elif record.get('type') == 'USER_INPUT' and record.get('source') == 'USER_EXPLICIT':
                    text = clean_automatic_title(clean_user_input(record.get('content')))
                    if text:
                        found = text.splitlines()[0][:120]
                        break
    except OSError:
        return None
    if stamp is not None:
        with _lock:
            _lru_set(_first_title_cache, key, (stamp, found), _FILE_META_CACHE_MAX)
    return found


def _parse_timestamp(value):
    """Convert an ISO 8601 / SQLite UTC timestamp string into Unix epoch seconds."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.year < 2000:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def first_timestamp(path):
    """Earliest recorded step timestamp in a transcript, or None."""
    chosen = preferred_transcript(path)
    if chosen is None:
        return None
    key = str(chosen)
    stamp = _path_stamp(chosen)
    if stamp is not None:
        with _lock:
            hit, meta_entry = _lru_get(_transcript_meta_by_path, key)
            if hit and meta_entry[0] == stamp:
                return meta_entry[1]['first_ts']
            hit, cached = _lru_get(_first_timestamp_cache, key)
            if hit and cached[0] == stamp:
                return cached[1]
    found = None
    try:
        with chosen.open('rb') as stream:
            for _ in range(15):
                raw = stream.readline(256 * 1024)
                if not raw:
                    break
                try:
                    record = json.loads(raw)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(record, dict):
                    ts = _parse_timestamp(record.get('created_at'))
                    if ts is not None:
                        found = ts
                        break
    except OSError:
        return None
    if stamp is not None:
        with _lock:
            _lru_set(_first_timestamp_cache, key, (stamp, found), _FILE_META_CACHE_MAX)
    return found


def _workspace_cwd(raw_uris):
    """First local folder path from Antigravity's `workspace_uris` JSON column."""
    if not isinstance(raw_uris, str) or not raw_uris.strip():
        return None
    try:
        uris = json.loads(raw_uris)
    except ValueError:
        return None
    for uri in uris if isinstance(uris, list) else []:
        if not isinstance(uri, str) or not uri.strip():
            continue
        raw = unquote(urlsplit(uri).path) if uri.startswith('file://') else uri.strip()
        if not os.path.isabs(raw) or '\x00' in raw:
            continue
        return os.path.realpath(raw) if os.path.isdir(raw) else os.path.normpath(raw)
    return None


def _open_readonly_sqlite(path, *, timeout=1.5, allow_immutable_fallback=True):
    """Open an Antigravity SQLite DB strictly read-only, with optional immutable fallback."""
    encoded = quote(str(path), safe='/:')
    suffixes = ['?mode=ro']
    if allow_immutable_fallback:
        suffixes.append('?mode=ro&immutable=1')
    else:
        suffixes.extend(['?mode=ro', '?mode=ro'])
    for idx, suffix in enumerate(suffixes):
        conn = None
        try:
            conn = sqlite3.connect(f'file:{encoded}{suffix}', uri=True, timeout=timeout)
            conn.row_factory = sqlite3.Row
            conn.execute('SELECT 1').fetchone()
            return conn
        except sqlite3.Error:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            if not allow_immutable_fallback and idx + 1 < len(suffixes):
                time.sleep(0.05)
            continue
    return None


def _parse_positive_number(value):
    val = _decode_arg(value)
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        num = float(val)
    elif isinstance(val, str):
        try:
            num = float(val.strip())
        except ValueError:
            return None
    else:
        return None
    return num if num > 0 and num == num and num != float('inf') else None


def _is_daemon_tool_call(call):
    if not isinstance(call, dict) or call.get('name') not in {'run_command', 'schedule'}:
        return False
    args = _decode_arg(call.get('args'))
    if not isinstance(args, dict):
        return False
    return _decode_arg(args.get('IsDaemon')) is True


def _is_cron_schedule_call(call):
    if not isinstance(call, dict) or call.get('name') != 'schedule':
        return False
    args = _decode_arg(call.get('args'))
    if not isinstance(args, dict):
        return False
    cron = _decode_arg(args.get('CronExpression'))
    return isinstance(cron, str) and bool(cron.strip())


def _is_manage_task_list_call(call):
    if not isinstance(call, dict) or call.get('name') != 'manage_task':
        return False
    args = _decode_arg(call.get('args'))
    if not isinstance(args, dict):
        return False
    return _decode_arg(args.get('Action')) == 'list'


def _strip_step_meta_prefix(content):
    if not isinstance(content, str):
        return ''
    lines = content.splitlines()
    start = 0
    while start < len(lines) and (not lines[start].strip() or STEP_META_LINE_RE.match(lines[start])):
        start += 1
    return '\n'.join(lines[start:]).lstrip()


def _timer_duration_seconds(matched_call, content):
    if isinstance(matched_call, dict) and matched_call.get('name') == 'schedule':
        args = _decode_arg(matched_call.get('args'))
        if isinstance(args, dict):
            cron = _decode_arg(args.get('CronExpression'))
            if not (isinstance(cron, str) and cron.strip()):
                dur = _parse_positive_number(args.get('DurationSeconds'))
                if dur is not None:
                    return dur
    if isinstance(content, str):
        match = TIMER_DESC_RE.search(content)
        if match:
            total = 0.0
            mults = {'ms': 0.001, 's': 1.0, 'm': 60.0, 'h': 3600.0}
            for num_s, unit in _DURATION_PART_RE.findall(match.group(1)):
                total += float(num_s) * mults.get(unit.lower(), 0.0)
            if total > 0:
                return total
    return None


def _parse_manage_task_list_content(content):
    """Return list[dict] for a `manage_task(Action='list')` DONE response, or None."""
    body = _strip_step_meta_prefix(content)
    if not body:
        return None
    if NO_BG_TASKS_RE.match(body):
        return []
    match = MANAGE_TASK_LIST_RE.match(body)
    if not match:
        return None
    if int(match.group(1)) == 0:
        return []
    try:
        items, _end = json.JSONDecoder().raw_decode(match.group(2).lstrip())
    except ValueError:
        return None
    if not isinstance(items, list):
        return None
    return [item for item in items if isinstance(item, dict)]


def _is_list_entry_daemon_cron(entry):
    if not isinstance(entry, dict) or entry.get('toolName') != 'schedule':
        return False
    summary = str(entry.get('toolSummary') or '').lower()
    desc = str(entry.get('description') or '').lstrip()
    return 'cron' in summary or desc.startswith('Cron:')


def _extract_scheduled_task_message(record):
    """Extract `(sender_task_id, msg_content)` from a scheduled task SYSTEM_MESSAGE, or `(None, None)`."""
    if not isinstance(record, dict) or record.get('type') != 'SYSTEM_MESSAGE':
        return None, None
    raw = record.get('content')
    if not isinstance(raw, str) or not raw:
        return None, None
    if _is_auto_nudge_content(raw) or extract_board_followup(raw)[0] is not None:
        return None, None
    blocks = [m.group(1).strip() for m in SYSTEM_WRAPPER_RE.finditer(raw)]
    if not blocks:
        blocks = [raw.strip()]
    for block in blocks:
        header = TASK_MSG_HEADER_RE.match(block)
        if not header:
            continue
        sender_tid = header.group(1)
        body = block[header.end():].lstrip()
        if TASK_MSG_ID_RE.match(body) or TASK_HEARTBEAT_RE.match(body) or TASK_TERMINAL_RE.match(body):
            continue
        return sender_tid, body
    return None, None


def _is_scheduled_turn_wakeup(record, daemon_task_ids, short_timer_ids, last_step_ts, last_reply_tool_less):
    """Return True if `record` is a scheduled/cron SYSTEM_MESSAGE initiating a new turn."""
    sender_tid, _body = _extract_scheduled_task_message(record)
    if not sender_tid or sender_tid in short_timer_ids:
        return False
    if daemon_task_ids and sender_tid in daemon_task_ids:
        return True
    cur_ts = _parse_timestamp(record.get('created_at')) or 0.0
    return bool(
        last_reply_tool_less
        and cur_ts > 0
        and last_step_ts > 0
        and (cur_ts - last_step_ts) >= 300
    )


def _is_system_restart_wakeup(record, last_reply_tool_less):
    if not last_reply_tool_less or record.get('type') != 'SYSTEM_MESSAGE' or record.get('source') != 'SYSTEM':
        return False
    content = record.get('content')
    return isinstance(content, str) and any(
        SYSTEM_RESTART_NOTICE_RE.match(block.group(1).strip())
        for block in SYSTEM_WRAPPER_RE.finditer(content)
    )


def _is_background_task_wakeup(record, short_timer_ids):
    """Recognize host task notifications that wake the model within the current turn."""
    raw = record.get('content')
    if (not isinstance(raw, str) or _is_auto_nudge_content(raw)
            or record.get('source') in {'USER', 'USER_EXPLICIT'}):
        return False
    blocks = [match[1].strip() for match in SYSTEM_WRAPPER_RE.finditer(raw)] or [raw.strip()]
    for block in blocks:
        header = TASK_MSG_HEADER_RE.match(block)
        if header and header.group(1) in short_timer_ids:
            continue
        body = block[header.end():].lstrip() if header else block
        task_ref = TASK_MSG_ID_RE.match(body)
        if task_ref:
            if TASK_TERMINAL_RE.match(body[task_ref.end():]):
                return True
        elif header and body and not TASK_HEARTBEAT_RE.match(body):
            return True
        elif body.lower().startswith('background command ') and TASK_TERMINAL_RE.match(body):
            return True
    return False


def _killed_task_ids(tool_calls):
    killed = []
    if not isinstance(tool_calls, list):
        return killed
    for call in tool_calls:
        if not isinstance(call, dict) or call.get('name') != 'manage_task':
            continue
        args = _decode_arg(call.get('args'))
        if not isinstance(args, dict):
            continue
        if _decode_arg(args.get('Action')) == 'kill':
            tid = _decode_arg(args.get('TaskId'))
            if isinstance(tid, str) and tid:
                killed.append(tid)
    return killed


def _background_task_summary(matched_call, content, tid):
    summary = ''
    if isinstance(matched_call, dict):
        args = _decode_arg(matched_call.get('args'))
        if isinstance(args, dict):
            for key in ('toolSummary', 'Description', 'CommandLine', 'Prompt'):
                val = _decode_arg(args.get(key))
                if isinstance(val, str) and val.strip():
                    summary = val.strip()
                    break
    if not summary and isinstance(content, str):
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith('Task Description:'):
                val = stripped[len('Task Description:'):].strip()
                if val:
                    summary = val
                    break
    if summary:
        summary = ' '.join(summary.split())
        if len(summary) > 90:
            summary = summary[:89] + '…'
        return summary
    return tid.rsplit('/', 1)[-1] if isinstance(tid, str) and tid else '后台任务'


def _background_task_log_path(resolved, short_id, content=''):
    match = BACKGROUND_TASK_LOG_RE.search(content)
    if match:
        try:
            uri = urlsplit(match.group(1))
            path = unquote(uri.path)
            if uri.netloc in {'', 'localhost'} and path.startswith('/') and '\x00' not in path:
                return Path(path)
        except ValueError:
            pass
    return resolved.parent.parent / 'tasks' / f'{short_id}.log'


def _active_background_tasks_from_records(records, resolved, *, is_subagent=False):
    """Extract unfinished non-daemon tasks from already-parsed tail records."""
    active_tasks = {}  # task_id -> (created_ts, record_idx, max_end_ts, summary, log_path)
    daemon_task_ids = set()
    pending_calls = []
    generic_idx = 0
    last_text_reply_idx = -1
    last_tool_less_reply_idx = -1
    last_send_message_idx = -1
    last_turn_start_idx = -1
    last_planner_is_swarm_wait = False
    last_swarm_wait_idx = -1
    prev_step_ts = 0.0

    for idx, record in enumerate(records):
        step_type = record.get('type')
        step_ts = _parse_timestamp(record.get('created_at')) or 0.0
        if step_ts > 0 and active_tasks:
            for tid, (_ts, _started_idx, max_end_ts, *_details) in list(active_tasks.items()):
                if max_end_ts is not None and step_ts > max_end_ts:
                    active_tasks.pop(tid, None)

        if step_type == 'USER_INPUT':
            last_planner_is_swarm_wait = False
            raw_content = record.get('content')
            if not _is_auto_nudge_content(raw_content):
                if record.get('source') == 'USER_EXPLICIT' or _record_board_followup(record)[0] is not None:
                    last_turn_start_idx = idx
        elif step_type == 'PLANNER_RESPONSE':
            raw_calls = record.get('tool_calls')
            pending_calls = [tc for tc in raw_calls if isinstance(tc, dict)] if isinstance(raw_calls, list) else []
            generic_idx = 0
            for tid in _killed_task_ids(pending_calls):
                active_tasks.pop(tid, None)
            if pending_calls:
                last_planner_is_swarm_wait = any(tc.get('name') == 'swarm_wait' for tc in pending_calls)
                if last_planner_is_swarm_wait:
                    last_swarm_wait_idx = idx
                if any(tc.get('name') == 'send_message' for tc in pending_calls):
                    last_send_message_idx = idx
            else:
                last_planner_is_swarm_wait = False
                if record.get('source') in {'MODEL', None} and record.get('status') != 'ERROR':
                    last_tool_less_reply_idx = idx
                    content = record.get('content')
                    if isinstance(content, str) and content.strip():
                        last_text_reply_idx = idx
                        cutoff = idx if not raw_calls and TEAM_HANDOFF_RE.search(content) else last_turn_start_idx
                        if cutoff >= 0:
                            for tid, (_ts, started_idx, *_details) in list(active_tasks.items()):
                                if started_idx < cutoff:
                                    active_tasks.pop(tid, None)
        elif step_type == 'GENERIC':
            matched_call = pending_calls[generic_idx] if generic_idx < len(pending_calls) else None
            generic_idx += 1
            status = record.get('status')
            content = record.get('content')
            if status == 'RUNNING' and isinstance(content, str):
                match = BACKGROUND_TASK_RE.search(content)
                if match:
                    tid = match.group(1)
                    if matched_call is not None and matched_call.get('name') in {'run_command', 'schedule'}:
                        is_daemon = _is_daemon_tool_call(matched_call)
                        is_cron = _is_cron_schedule_call(matched_call)
                    else:
                        has_daemon = any(_is_daemon_tool_call(tc) for tc in pending_calls)
                        has_non_daemon_bg = any(
                            tc.get('name') in {'run_command', 'schedule'} and not _is_daemon_tool_call(tc)
                            for tc in pending_calls
                        )
                        is_daemon = has_daemon and not has_non_daemon_bg
                        is_cron = any(_is_cron_schedule_call(tc) for tc in pending_calls)
                    if is_daemon or is_cron or CRON_DESC_RE.search(content):
                        daemon_task_ids.add(tid)
                    if not is_daemon:
                        dur = _timer_duration_seconds(matched_call, content)
                        max_end_ts = (step_ts + dur + 30.0) if (step_ts > 0 and dur is not None and dur > 0) else None
                        summary = _background_task_summary(matched_call, content, tid)
                        log_path = None
                        if max_end_ts is None:
                            log_path = _background_task_log_path(resolved, tid.rsplit('/', 1)[-1], content)
                        active_tasks[tid] = (step_ts, idx, max_end_ts, summary, log_path)
            elif status == 'DONE' and isinstance(content, str):
                allow_task_list = (
                    matched_call is None
                    or _is_manage_task_list_call(matched_call)
                    or any(_is_manage_task_list_call(tc) for tc in pending_calls)
                )
                if allow_task_list:
                    listed = _parse_manage_task_list_content(content)
                    if listed is not None:
                        live_non_daemon_ids = set()
                        for entry in listed:
                            tid = entry.get('taskId')
                            if not isinstance(tid, str):
                                continue
                            if _is_list_entry_daemon_cron(entry):
                                daemon_task_ids.add(tid)
                            else:
                                live_non_daemon_ids.add(tid)
                        for tid in list(active_tasks):
                            if tid not in live_non_daemon_ids:
                                active_tasks.pop(tid, None)
        elif step_type == 'SYSTEM_MESSAGE':
            content = record.get('content')
            if isinstance(content, str):
                if active_tasks:
                    blocks = [m.group(1).strip() for m in SYSTEM_WRAPPER_RE.finditer(content)] or [content.strip()]
                    for block in blocks:
                        header = TASK_MSG_HEADER_RE.match(block)
                        sender = header.group(1) if header else None
                        body = block[header.end():].lstrip() if header else block
                        task_ref = TASK_MSG_ID_RE.match(body)
                        tid = task_ref.group(1) if task_ref else sender
                        if tid not in active_tasks or (sender and sender != tid):
                            continue
                        if task_ref:
                            body = body[task_ref.end():]
                        ts, started_idx, max_end_ts, summary, log_path = active_tasks[tid]
                        if TASK_HEARTBEAT_RE.match(body):
                            active_tasks[tid] = (max(ts, step_ts), started_idx, max_end_ts, summary, log_path)
                        elif TASK_TERMINAL_RE.match(body) or (sender and (max_end_ts is not None or tid in daemon_task_ids)):
                            active_tasks.pop(tid, None)
                if not _is_auto_nudge_content(content):
                    if (_record_board_followup(record)[0] is not None
                            or extract_workflow_trigger(content)[0] is not None):
                        last_turn_start_idx = idx
                    else:
                        sender_tid, _body = _extract_scheduled_task_message(record)
                        if sender_tid and (
                            sender_tid in daemon_task_ids
                            or (step_ts > 0 and prev_step_ts > 0 and (step_ts - prev_step_ts) >= 300)
                        ):
                            last_turn_start_idx = idx

        if step_ts > 0:
            prev_step_ts = step_ts

    if last_planner_is_swarm_wait and last_text_reply_idx >= 0 and last_swarm_wait_idx > last_text_reply_idx:
        for tid, (_ts, started_idx, *_details) in list(active_tasks.items()):
            if started_idx < last_text_reply_idx:
                active_tasks.pop(tid, None)

    if is_subagent and last_send_message_idx >= 0 and last_tool_less_reply_idx >= last_send_message_idx:
        for tid, (_ts, started_idx, *_details) in list(active_tasks.items()):
            if started_idx < last_send_message_idx:
                active_tasks.pop(tid, None)

    return {tid: (ts, max_end_ts, summary, log_path)
            for tid, (ts, _idx, max_end_ts, summary, log_path) in active_tasks.items()}


def _parse_active_background_tasks(resolved, *, is_subagent=False):
    """Extract unfinished non-daemon tasks and their log paths from the transcript tail."""
    records, _offset, _size = _read_tail_records(resolved, tail_bytes=_BG_TASK_TAIL_BYTES)
    return _active_background_tasks_from_records(records, resolved, is_subagent=is_subagent)


def _format_active_background_tasks(resolved, active, *, now=None):
    """Format cached background task map with live liveness checks on log files."""
    if not active:
        return []
    effective_now = time.time() if now is None else now
    items = []
    for tid, val in active.items():
        ts, max_end_ts = val[:2]
        short_id = tid.rsplit('/', 1)[-1]
        summary = (val[2] if len(val) > 2 else None) or short_id
        activity_ts = ts or 0.0
        flags = {}
        if effective_now and max_end_ts is not None and max_end_ts <= effective_now:
            continue
        if max_end_ts is None:
            log_path = val[3] if len(val) > 3 else _background_task_log_path(resolved, short_id)
            empty_log = False
            if log_path is not None:
                # Check on every poll, even when the transcript itself is cached.
                try:
                    log = Path(log_path).lstat()
                    if stat.S_ISREG(log.st_mode):
                        activity_ts = max(activity_ts, log.st_mtime)
                        empty_log = log.st_size == 0
                except OSError:
                    pass
            if effective_now > 0 and activity_ts > 0:
                silent_age = effective_now - activity_ts
                if silent_age >= (180 if empty_log else 600):
                    flags['stalled_hint'] = True
                    summary += '（疑似卡住 · 长时间无输出）'
        if effective_now and activity_ts and (effective_now - activity_ts) > _BG_TASK_MAX_AGE_SECONDS:
            continue
        items.append({
            'id': 'bg:' + short_id,
            'name': '后台任务',
            'summary': summary,
            'updated_at': activity_ts,
            'kind': 'background_task',
            **flags,
        })
    items.sort(key=lambda x: (x['updated_at'], x['id']), reverse=True)
    return items[:6]


def active_background_tasks(path, *, now=None, is_subagent=False):
    """Return display entries for unfinished non-daemon background tasks in transcript."""
    chosen = preferred_transcript(path)
    if chosen is None:
        return []
    try:
        resolved = chosen.resolve()
        st = resolved.stat()
    except OSError:
        return []
    cache_key = (str(resolved), bool(is_subagent))
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _lock:
        hit, cached = _lru_get(_background_task_cache, cache_key)
    if not hit or cached[0] != stamp:
        parsed = _parse_active_background_tasks(resolved, is_subagent=bool(is_subagent))
        with _lock:
            _lru_set(_background_task_cache, cache_key, (stamp, dict(parsed)), _BACKGROUND_TASK_CACHE_MAX)
        active = parsed
    else:
        active = cached[1]
    return _format_active_background_tasks(resolved, active, now=now)


def has_active_background_task(path, *, now=None, is_subagent=False):
    """Return True if the transcript has an unfinished non-daemon background task."""
    return bool(active_background_tasks(path, now=now, is_subagent=is_subagent))


_SUMMARY_COLUMNS = (
    'conversation_id', 'status', 'not_fully_idle', 'killed', 'last_modified_time',
    'parent_conversation_id', 'nesting_depth', 'agent_name', 'title', 'workspace_uris',
    'last_user_input_time', 'step_count',
)
_SUMMARY_ID_BATCH = 400


@dataclass
class _SummaryCursor:
    columns: tuple
    all_row_ids: set
    max_modified_time: object
    max_user_input_time: object
    max_rowid: int | None
    running_or_not_idle_ids: set
    parent_table_subagents: set
    parent_table_map: dict


@dataclass
class _SummaryRead:
    rows: list
    cursor: _SummaryCursor | None = None
    affected: set | None = None
    failed: bool = False
    present: bool = True
    parent_subagents: set = field(default_factory=set)
    parents: dict = field(default_factory=dict)


def _parent_table_rows(conn, tables):
    subagents, parents = set(), {}
    if 'conversation_parents' not in tables:
        return subagents, parents
    columns = {row[1] for row in conn.execute('PRAGMA table_info(conversation_parents)')}
    if 'conversation_id' not in columns:
        return subagents, parents
    parent = 'parent_id' if 'parent_id' in columns else 'NULL'
    for cid, parent_id in conn.execute(f'SELECT conversation_id, {parent} FROM conversation_parents'):
        if isinstance(cid, str) and UUID_RE.fullmatch(cid):
            subagents.add(cid)
            if isinstance(parent_id, str) and UUID_RE.fullmatch(parent_id) and parent_id != cid:
                parents[cid] = parent_id
    return subagents, parents


def _summary_watermarks(conn, columns):
    # Separate scalar subqueries let SQLite use the COUNT and indexed MAX fast paths.
    user_max = (
        '(SELECT MAX(last_user_input_time) FROM conversation_summaries)'
        if 'last_user_input_time' in columns else 'NULL'
    )
    return conn.execute(
        'SELECT (SELECT COUNT(*) FROM conversation_summaries), '
        '(SELECT MAX(last_modified_time) FROM conversation_summaries), ' + user_max,
    ).fetchone()


def _summary_max_rowid(conn):
    try:
        return conn.execute('SELECT MAX(_rowid_) FROM conversation_summaries').fetchone()[0]
    except sqlite3.OperationalError as exc:
        if 'no such column' in str(exc):
            return None  # Legacy WITHOUT ROWID layouts can still use the timestamp indexes.
        raise


def _summary_rows_by_id(conn, projection, ids):
    ids = iter(ids)
    while batch := tuple(islice(ids, _SUMMARY_ID_BATCH)):
        placeholders = ','.join('?' for _ in batch)
        yield from conn.execute(f'{projection} WHERE conversation_id IN ({placeholders})', batch)


def _is_valid_summary_id(value):
    return isinstance(value, str) and UUID_RE.fullmatch(value) is not None


def _summary_row_running(data):
    return data.get('status') == 'CASCADE_RUN_STATUS_RUNNING' or bool(data.get('not_fully_idle'))


def _summary_columns(conn, fields=_SUMMARY_COLUMNS):
    available = {row[1] for row in conn.execute('PRAGMA table_info(conversation_summaries)')}
    return tuple(name for name in fields if name in available)


def _read_summary_rows(conn, previous):
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE name IN ('conversation_summaries', 'conversation_parents')",
    )}
    parent_subagents, parents = _parent_table_rows(conn, tables)
    columns = _summary_columns(conn)
    available = set(columns)
    if 'conversation_id' not in available:
        raise sqlite3.OperationalError('conversation_summaries has no conversation_id')
    projection = f"SELECT {', '.join(columns)} FROM conversation_summaries"
    has_modified = 'last_modified_time' in available
    can_increment = (previous is not None and previous.columns == columns
                     and previous.max_modified_time is not None and has_modified)
    if not can_increment:
        rows = [dict(row) for row in conn.execute(projection)]
        ids = {row['conversation_id'] for row in rows if _is_valid_summary_id(row['conversation_id'])}
        cursor = None
        if has_modified and len(ids) == len(rows):
            _, modified_max, user_max = _summary_watermarks(conn, available)
            running = {row['conversation_id'] for row in rows if _summary_row_running(row)}
            cursor = _SummaryCursor(columns, ids, modified_max, user_max, _summary_max_rowid(conn),
                                    running, parent_subagents, parents)
        return _SummaryRead(rows, cursor, parent_subagents=parent_subagents, parents=parents)

    parent_changed = previous.parent_table_subagents ^ parent_subagents
    parent_changed.update(cid for cid in previous.parent_table_map.keys() | parents.keys()
                          if previous.parent_table_map.get(cid) != parents.get(cid))
    count, modified_max, user_max = _summary_watermarks(conn, available)
    # Separate indexed range and PK lookups avoid a planner full-scan when a legacy
    # database has an index for only one of the timestamp columns.
    rows_by_id = {}
    ranges = [('last_modified_time', previous.max_modified_time)]
    if 'last_user_input_time' in available and previous.max_user_input_time is not None:
        ranges.append(('last_user_input_time', previous.max_user_input_time))
    max_rowid = _summary_max_rowid(conn) if previous.max_rowid is not None else None
    if max_rowid is not None:
        # A newly inserted historical row can predate both timestamp watermarks.
        # Include the boundary rowid because SQLite can reuse a just-deleted maximum rowid.
        ranges.append(('_rowid_', previous.max_rowid))
    for column, watermark in ranges:
        for row in conn.execute(f'{projection} WHERE {column} >= ?', (watermark,)):
            rows_by_id[row['conversation_id']] = dict(row)
    to_recheck = (previous.running_or_not_idle_ids | parent_changed) - rows_by_id.keys()
    for row in _summary_rows_by_id(conn, projection, to_recheck):
        rows_by_id[row['conversation_id']] = dict(row)
    seen_ids = {cid for cid in rows_by_id if _is_valid_summary_id(cid)}
    added, deleted = seen_ids - previous.all_row_ids, set()
    if (count != len(previous.all_row_ids) + len(added)
            or (max_rowid is not None and max_rowid < previous.max_rowid)):
        current_ids = {cid for (cid,) in conn.execute('SELECT conversation_id FROM conversation_summaries')
                       if _is_valid_summary_id(cid)}
        deleted = previous.all_row_ids - current_ids
        added = current_ids - previous.all_row_ids
        for row in _summary_rows_by_id(conn, projection, added - seen_ids):
            rows_by_id[row['conversation_id']] = dict(row)
        if count != len(current_ids):
            return _read_summary_rows(conn, None)

    affected = rows_by_id.keys() | deleted | parent_changed
    # Publish the new cursor only after every query in this snapshot succeeded.
    previous.all_row_ids.difference_update(deleted)
    previous.all_row_ids.update(added)
    previous.running_or_not_idle_ids.difference_update(affected)
    previous.running_or_not_idle_ids.update(cid for cid, row in rows_by_id.items()
                                          if _is_valid_summary_id(cid) and _summary_row_running(row))
    cursor = _SummaryCursor(columns, previous.all_row_ids, modified_max, user_max, max_rowid,
                            previous.running_or_not_idle_ids, parent_subagents, parents)
    return _SummaryRead(list(rows_by_id.values()), cursor, affected, parent_subagents=parent_subagents, parents=parents)


def _read_app_summary_db(base, app, previous=None):
    db_path = base / app / 'conversation_summaries.db'
    try:
        if not stat.S_ISREG(db_path.lstat().st_mode):
            return _SummaryRead([], present=False)
    except OSError:
        return _SummaryRead([], present=False)
    conn = _open_readonly_sqlite(db_path, timeout=1.5, allow_immutable_fallback=False)
    if conn is None:
        return _SummaryRead([], failed=True)
    with closing(conn):
        try:
            conn.execute('BEGIN')
            return _read_summary_rows(conn, previous)
        except sqlite3.Error:
            if previous is not None:
                # Re-read from a fresh snapshot with the projected full-scan path.
                try:
                    conn.rollback()
                    conn.execute('BEGIN')
                    return _read_summary_rows(conn, None)
                except sqlite3.Error:
                    pass
            return _SummaryRead([], failed=True)


def _project_summary_rows(rows, app, raw_subagents, raw_parent_by_child):
    raw_summaries, raw_child_rows = {}, {}
    for row in rows:
        data = dict(row)
        cid = data.get('conversation_id')
        if not isinstance(cid, str) or not UUID_RE.fullmatch(cid):
            continue
        status = data.get('status') or ''
        not_idle = bool(data.get('not_fully_idle'))
        killed = bool(data.get('killed'))
        updated_at = _parse_timestamp(data.get('last_modified_time')) or 0.0
        raw_parent = data.get('parent_conversation_id')
        parent_id = (raw_parent if isinstance(raw_parent, str) and UUID_RE.fullmatch(raw_parent) and raw_parent != cid
                     else raw_parent_by_child.get(cid))
        is_subagent = (
            cid in raw_subagents
            or bool(raw_parent)
            or (isinstance(data.get('nesting_depth'), int) and data['nesting_depth'] > 0)
            or bool(data.get('agent_name'))
        )
        if is_subagent:
            if parent_id:
                prev_child = raw_child_rows.get(cid)
                replace = (
                    prev_child is None
                    or updated_at > prev_child['updated_at']
                    or (
                        updated_at == prev_child['updated_at']
                        and not killed
                        and (
                            prev_child['killed']
                            or (status == 'CASCADE_RUN_STATUS_RUNNING' and prev_child['status'] != 'CASCADE_RUN_STATUS_RUNNING')
                            or (not_idle and not prev_child['not_fully_idle'] and prev_child['status'] != 'CASCADE_RUN_STATUS_RUNNING')
                        )
                    )
                )
                if replace:
                    raw_agent = data.get('agent_name')
                    agent_name = raw_agent.strip()[:80] if isinstance(raw_agent, str) else ''
                    raw_child_title = data.get('title')
                    child_title = raw_child_title.strip()[:120] if isinstance(raw_child_title, str) else ''
                    raw_child_rows[cid] = {
                        'cid': cid,
                        'parent_id': parent_id,
                        'status': status,
                        'not_fully_idle': not_idle,
                        'killed': killed,
                        'app': app,
                        'agent_name': agent_name,
                        'title': child_title,
                        'updated_at': updated_at,
                    }
            raw_subagents.add(cid)
            raw_summaries.pop(cid, None)
            continue
        if killed:
            continue
        previous = raw_summaries.get(cid)
        if previous and previous.get('updated_at', 0.0) > updated_at:
            continue
        title = clean_automatic_title(data.get('title'))[:500] or None
        raw_summaries[cid] = {
            'native_session_id': cid,
            'summary_title': title,
            'cwd': _workspace_cwd(data.get('workspace_uris')) or (previous or {}).get('cwd'),
            'updated_at': updated_at,
            'step_count': _summary_step_count(data),
            'prompt_at': _parse_timestamp(data.get('last_user_input_time')),
            'status': status,
            'not_fully_idle': not_idle,
            'running': status == 'CASCADE_RUN_STATUS_RUNNING' or not_idle,
            'idle': status == 'CASCADE_RUN_STATUS_IDLE' and not not_idle,
            'app_dir': app,
        }
    return raw_summaries, raw_subagents, raw_child_rows




def _scan_single_app_summary_db(base, app):
    """Read a single app's summary, subagent and parent projections (read only)."""
    result = _read_app_summary_db(base, app)
    summaries, subagents, children = _project_summary_rows(
        result.rows, app, set(result.parent_subagents), result.parents,
    )
    return summaries, subagents, result.parents, children, result.failed, result.present


def _child_rows_to_map(child_rows):
    children_map = {}
    for info in child_rows.values():
        if info['killed']:
            continue
        children_map.setdefault(info['parent_id'], []).append({
            'cid': info['cid'],
            'status': info['status'],
            'not_fully_idle': info['not_fully_idle'],
            'app': info['app'],
            'agent_name': info['agent_name'],
            'title': info['title'],
            'updated_at': info['updated_at'],
        })
    return children_map


def _merge_app_summaries(app_summaries, app_subagents, app_pbc, app_child_rows):
    """Merge per-app summary DB results across `APP_DIRS`."""
    subagents = set()
    parent_by_child = {}
    for app in APP_DIRS:
        subagents.update(app_subagents.get(app) or ())
        parent_by_child.update(app_pbc.get(app) or {})

    summaries = {}
    child_rows = {}
    for app in APP_DIRS:
        for cid, info in (app_child_rows.get(app) or {}).items():
            prev_child = child_rows.get(cid)
            updated_at = info['updated_at']
            killed = info['killed']
            status = info['status']
            not_idle = info['not_fully_idle']
            replace = (
                prev_child is None
                or updated_at > prev_child['updated_at']
                or (
                    updated_at == prev_child['updated_at']
                    and not killed
                    and (
                        prev_child['killed']
                        or (status == 'CASCADE_RUN_STATUS_RUNNING' and prev_child['status'] != 'CASCADE_RUN_STATUS_RUNNING')
                        or (not_idle and not prev_child['not_fully_idle'] and prev_child['status'] != 'CASCADE_RUN_STATUS_RUNNING')
                    )
                )
            )
            if replace:
                child_rows[cid] = info

        for cid, item in (app_summaries.get(app) or {}).items():
            if cid in subagents:
                continue
            previous = summaries.get(cid)
            if previous and previous.get('updated_at', 0.0) > item.get('updated_at', 0.0):
                continue
            merged = dict(item)
            if not merged.get('cwd') and previous and previous.get('cwd'):
                merged['cwd'] = previous['cwd']
            summaries[cid] = merged

    children_map = _child_rows_to_map(child_rows)
    return summaries, subagents, parent_by_child, children_map


def _scan_desktop_summaries_with_health(gemini_home=None):
    """Read Antigravity's conversation_summaries.db across app data dirs (read only).

    Returns `(summaries_by_id, subagent_ids, children_map, failed_apps, present_apps)`.
    Subagents (nested, named agents, child conversations, or killed/non-user
    cascades) are collected in `subagent_ids` and never included in `summaries_by_id`.
    Non-killed child rows are indexed in `children_map` by `parent_conversation_id`.
    """
    base = Path(gemini_home) if gemini_home else GEMINI_HOME
    app_summaries = {}
    app_subagents = {}
    app_pbc = {}
    app_child_rows = {}
    failed_apps = set()
    present_apps = set()
    for app in APP_DIRS:
        raw_sums, raw_subs, raw_pbc, raw_children, failed, present = _scan_single_app_summary_db(base, app)
        if present:
            present_apps.add(app)
        if failed:
            failed_apps.add(app)
        app_summaries[app] = raw_sums
        app_subagents[app] = raw_subs
        app_pbc[app] = raw_pbc
        app_child_rows[app] = raw_children
    summaries, subagents, _pbc, children_map = _merge_app_summaries(
        app_summaries, app_subagents, app_pbc, app_child_rows,
    )
    return summaries, subagents, children_map, failed_apps, present_apps


def _scan_desktop_summaries(gemini_home=None):
    """Read Antigravity's conversation_summaries.db across app data dirs (read only).

    Returns `(summaries_by_id, subagent_ids, children_map)`. Subagents (nested,
    named agents, child conversations, or killed/non-user cascades) are
    collected in `subagent_ids` and never included in `summaries_by_id`.
    Non-killed child rows are indexed in `children_map` by `parent_conversation_id`.
    """
    return _scan_desktop_summaries_with_health(gemini_home)[:3]


def _descendant_transcript(cid, app, gemini_home=None):
    base = Path(gemini_home) if gemini_home else GEMINI_HOME
    if app:
        logs = base / app / 'brain' / cid / '.system_generated' / 'logs'
        chosen = preferred_transcript(logs / 'transcript.jsonl') or preferred_transcript(logs / 'transcript_full.jsonl')
        if chosen is not None:
            return chosen
    return find_transcript(cid, gemini_home=base)


def _collect_descendants(cid, children_map):
    descendants = []
    if cid and children_map:
        visited = {cid}
        children = children_map.get(cid) or ()
        queue = deque(children.values() if isinstance(children, dict) else children)
        while queue:
            child = queue.popleft()
            child_cid = child.get('cid')
            if not child_cid or child_cid in visited:
                continue
            visited.add(child_cid)
            descendants.append(child)
            if child_cid in children_map:
                children = children_map[child_cid]
                queue.extend(children.values() if isinstance(children, dict) else children)
    return descendants


def _latest_subagent_step(desc_path):
    """Return (summary, step_ts) from the latest MODEL PLANNER_RESPONSE in the tail (cached)."""
    if desc_path is None:
        return '', 0.0
    try:
        resolved = Path(desc_path).resolve()
        st = resolved.stat()
    except OSError:
        return '', 0.0
    cache_key = str(resolved)
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _lock:
        hit, cached = _lru_get(_subagent_step_cache, cache_key)
    if hit and cached[0] == stamp:
        return cached[1]

    records, _offset, _size = _read_tail_records(resolved, tail_bytes=_SUBAGENT_STEP_TAIL_BYTES)
    summary = ''
    step_ts = 0.0
    for record in reversed(records):
        if not isinstance(record, dict):
            continue
        if record.get('type') != 'PLANNER_RESPONSE':
            continue
        if record.get('source') not in {'MODEL', None}:
            continue
        ts = _parse_timestamp(record.get('created_at')) or 0.0
        tool_calls = record.get('tool_calls')
        if isinstance(tool_calls, list) and tool_calls:
            raw = _summarize_tool_calls(tool_calls)
            if raw:
                summary = _clean_single_line(raw.replace('`', ''), 100)
                step_ts = ts
                break
        content = record.get('content')
        if isinstance(content, str) and content.strip():
            summary = _clean_single_line(content, 100)
            step_ts = ts
            break

    result = (summary, step_ts)
    with _lock:
        _lru_set(_subagent_step_cache, cache_key, (stamp, result), _SUBAGENT_STEP_CACHE_MAX)
    return result


def _subagent_parent_row(connections, native_id):
    parent_id, name, title = None, '', ''
    for conn in connections:
        try:
            row = conn.execute('SELECT parent_id FROM conversation_parents WHERE conversation_id=?',
                               (native_id,)).fetchone()
            if row and isinstance(row[0], str) and UUID_RE.fullmatch(row[0]) and row[0] != native_id:
                parent_id = row[0]
        except sqlite3.Error:
            pass
        try:
            row = conn.execute('SELECT parent_conversation_id, agent_name, title FROM conversation_summaries '
                               'WHERE conversation_id=?', (native_id,)).fetchone()
        except sqlite3.Error:
            try:
                columns = _summary_columns(conn, ('conversation_id', 'parent_conversation_id', 'agent_name', 'title'))
                row = conn.execute(f"SELECT {', '.join(columns)} FROM conversation_summaries WHERE conversation_id=?",
                                   (native_id,)).fetchone() if 'conversation_id' in columns else None
            except sqlite3.Error:
                row = None
        if row:
            data = dict(row)
            parent = data.get('parent_conversation_id')
            if isinstance(parent, str) and UUID_RE.fullmatch(parent) and parent != native_id:
                parent_id = parent
            agent = data.get('agent_name')
            if isinstance(agent, str) and agent.strip():
                name = agent.strip()[:80]
            label = data.get('title')
            if isinstance(label, str) and label.strip():
                title = label.strip()[:120]
    return parent_id, name or title


def subagent_parent_info(native_id, gemini_home=None):
    """Find the root and agent name by indexed conversation ID, even before a transcript exists."""
    if not isinstance(native_id, str) or not UUID_RE.fullmatch(native_id):
        return None, ''
    base = Path(gemini_home) if gemini_home else GEMINI_HOME
    fingerprint = []
    db_paths = []
    for app in APP_DIRS:
        db_path = base / app / 'conversation_summaries.db'
        try:
            info = db_path.lstat()
            if stat.S_ISREG(info.st_mode):
                db_paths.append(db_path)
                fingerprint.append((app, info.st_ino, info.st_mtime_ns, info.st_size))
                wal = db_path.with_name(db_path.name + '-wal').stat()
                fingerprint.append((app + '-wal', wal.st_ino, wal.st_mtime_ns, wal.st_size))
        except OSError:
            continue
    key = (str(base), native_id)
    fingerprint = tuple(fingerprint)
    now = time.monotonic()
    with _lock:
        hit, cached = _lru_get(_subagent_parent_cache, key)
        if hit and cached[0] == fingerprint and cached[1] > now:
            return cached[2]

    with ExitStack() as stack:
        connections = []
        for path in db_paths:
            conn = _open_readonly_sqlite(path, timeout=0.05)
            if conn is not None:
                connections.append(stack.enter_context(closing(conn)))
        seen = {native_id}
        root, agent_name = None, ''
        cur = native_id
        for _ in range(16):
            nxt, name = _subagent_parent_row(connections, cur)
            if not nxt or nxt in seen:
                break
            if cur == native_id:
                agent_name = name
            seen.add(nxt)
            root = cur = nxt
    result = (root, agent_name)
    with _lock:
        _lru_set(_subagent_parent_cache, key, (fingerprint, now + _SUBAGENT_PARENT_CACHE_TTL, result), _SUBAGENT_PARENT_CACHE_MAX)
    return result


def _resolve_root_transcript(cid, transcripts=None, *, gemini_home=None, root_transcript=None):
    root_path = preferred_transcript(root_transcript) if root_transcript else None
    if root_path is None and transcripts and cid in transcripts:
        entry = transcripts[cid]
        cand = entry[0] if isinstance(entry, tuple) else entry
        root_path = preferred_transcript(cand)
    if root_path is None and cid:
        root_path = find_transcript(cid, gemini_home=gemini_home)
    return root_path


def _root_turn_context(root_path):
    """Extract current turn start, final-answer tail status, and error-stopped subagents from root tail."""
    empty = {'last_turn_start_ts': 0.0, 'tail_is_final_answer': False, 'stopped_subagents': {}}
    chosen = preferred_transcript(root_path) if root_path else None
    if chosen is None:
        return empty
    try:
        resolved = chosen.resolve()
        st = resolved.stat()
    except OSError:
        return empty
    key = str(resolved)
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _lock:
        hit, cached = _lru_get(_root_turn_ctx_cache, key)
    if hit and cached[0] == stamp:
        return cached[1]
    records, _offset, _size = _read_tail_records(resolved, tail_bytes=_BG_TASK_TAIL_BYTES)
    last_turn_start_ts = 0.0
    stopped_subagents = {}
    for rec in records:
        step_type = rec.get('type')
        step_ts = _parse_timestamp(rec.get('created_at')) or 0.0
        content = rec.get('content')
        if step_type == 'USER_INPUT':
            if not _is_auto_nudge_content(content):
                if rec.get('source') == 'USER_EXPLICIT' or _record_board_followup(rec)[0] is not None:
                    if step_ts > last_turn_start_ts:
                        last_turn_start_ts = step_ts
        elif step_type == 'SYSTEM_MESSAGE' and isinstance(content, str):
            for match in SUBAGENT_ERROR_STOPPED_RE.finditer(content):
                sub_id = match.group(1).lower()
                if step_ts > stopped_subagents.get(sub_id, 0.0):
                    stopped_subagents[sub_id] = step_ts
            if not _is_auto_nudge_content(content):
                if _record_board_followup(rec)[0] is not None or extract_workflow_trigger(content)[0] is not None:
                    if step_ts > last_turn_start_ts:
                        last_turn_start_ts = step_ts
    tail_is_final = False
    if records:
        last = records[-1]
        last_content = last.get('content')
        tail_is_final = bool(
            last.get('type') == 'PLANNER_RESPONSE'
            and last.get('status') == 'DONE'
            and not last.get('tool_calls')
            and isinstance(last_content, str)
            and last_content.strip()
        )
    ctx = {
        'last_turn_start_ts': last_turn_start_ts,
        'tail_is_final_answer': tail_is_final,
        'stopped_subagents': stopped_subagents,
    }
    with _lock:
        _lru_set(_root_turn_ctx_cache, key, (stamp, ctx), _ROOT_TURN_CTX_CACHE_MAX)
    return ctx


def _descendant_bg_active(child, desc_path, root_ctx, *, now=None):
    """Return True if an idle not_fully_idle descendant still has live background work for the current turn."""
    if desc_path is None:
        return False
    bg_tasks = active_background_tasks(desc_path, now=now, is_subagent=True)
    if not bg_tasks:
        return False
    child_activity = float(child.get('updated_at') or 0.0)
    for task in bg_tasks:
        ts = float(task.get('updated_at') or 0.0)
        if ts > child_activity:
            child_activity = ts
    try:
        mtime = desc_path.stat().st_mtime
        if mtime > child_activity:
            child_activity = mtime
    except OSError:
        pass
    if root_ctx:
        stopped_ts = root_ctx['stopped_subagents'].get(str(child.get('cid') or '').lower())
        if stopped_ts and child_activity <= stopped_ts + 5.0:
            return False
        turn_start = root_ctx['last_turn_start_ts']
        if root_ctx['tail_is_final_answer'] and turn_start > 0 and child_activity > 0 and child_activity < turn_start - 2.0:
            return False
    return True


def _has_active_background_work(cid, children_map, transcripts=None, now=None, *, gemini_home=None, root_transcript=None):
    """Return True if `cid` has a running descendant or unfinished non-daemon background task."""
    descendants = _collect_descendants(cid, children_map)

    for child in descendants:
        if child.get('status') == 'CASCADE_RUN_STATUS_RUNNING':
            return True

    root_path = _resolve_root_transcript(cid, transcripts=transcripts, gemini_home=gemini_home, root_transcript=root_transcript)
    if root_path is not None and has_active_background_task(root_path, now=now):
        return True

    root_ctx = None
    for child in descendants:
        if not child.get('not_fully_idle'):
            continue
        desc_path = _descendant_transcript(child['cid'], child.get('app'), gemini_home=gemini_home)
        if desc_path is None:
            continue
        if root_ctx is None and root_path is not None:
            root_ctx = _root_turn_context(root_path)
        if _descendant_bg_active(child, desc_path, root_ctx, now=now):
            return True

    return False


def inspect_transcript_tail(path):
    """Inspect the latest non-checkpoint record with a bounded adaptive tail read."""
    result = dict(_EMPTY_TAIL_INFO)
    chosen = preferred_transcript(path) if path is not None else None
    if chosen is None:
        return result
    try:
        st = chosen.stat()
    except OSError:
        return result
    key = _cached_realpath(str(chosen))
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _lock:
        hit, meta_entry = _lru_get(_transcript_meta_by_path, key)
        if hit and meta_entry[0] == stamp:
            return dict(meta_entry[1]['tail_info'])
        hit, cached = _lru_get(_tail_inspect_cache, key)
        if hit and cached[0] == stamp:
            return dict(cached[1])
    size = st.st_size
    result['exists'] = True
    if size <= 0:
        with _lock:
            _lru_set(_tail_inspect_cache, key, (stamp, dict(result)), _FILE_META_CACHE_MAX)
        return result
    _read_transcript_tail(chosen, result)
    with _lock:
        _lru_set(_tail_inspect_cache, key, (stamp, dict(result)), _FILE_META_CACHE_MAX)
    return result


def _read_transcript_tail(chosen, result):
    """Bounded adaptive JSONL tail read, including oversized full-log records."""
    try:
        size = chosen.stat().st_size
        with chosen.open('rb') as stream:
            for limit in (65536, 512 * 1024, 4 * 1024 * 1024):
                offset = max(0, size - limit)
                stream.seek(offset)
                chunk = stream.read()
                # Do not mistake the partial first line for a complete record.
                if offset:
                    newline = chunk.find(b'\n')
                    chunk = chunk[newline + 1:] if newline >= 0 else b''
                candidate = dict(_EMPTY_TAIL_INFO, exists=True)
                if _parse_tail_info_from_chunk(chunk, candidate):
                    result.update(candidate)
                    return
                if offset == 0:
                    break
        if chosen.name == 'transcript_full.jsonl':
            compact = chosen.with_name('transcript.jsonl')
            if compact.is_file():
                _read_transcript_tail(compact, result)
    except OSError:
        return


def _parse_tail_info_from_chunk(chunk, result):
    lines = chunk.decode('utf-8', errors='replace').splitlines()
    for raw_line in reversed(lines):
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            return False
        if not isinstance(rec, dict):
            return False
        step_at = _parse_timestamp(rec.get('created_at')) or 0.0
        result['tail_step_at'] = max(result.get('tail_step_at', 0.0), step_at)
        step_index = rec.get('step_index')
        if isinstance(step_index, int) and not isinstance(step_index, bool):
            result['tail_step_index'] = max(result.get('tail_step_index', -1), step_index)
        rec_type = rec.get('type')
        if rec_type == 'CHECKPOINT':
            continue
        status = rec.get('status')
        continued = _is_stream_interrupted_continue(rec)
        is_error = (rec_type == 'PLANNER_RESPONSE' and status == 'ERROR') or (
            rec_type == 'ERROR_MESSAGE' and not continued)
        is_canceled = rec_type == 'PLANNER_RESPONSE' and status == 'CANCELED'
        content = rec.get('content')
        is_final = (
            rec_type == 'PLANNER_RESPONSE' and status == 'DONE'
            and not rec.get('tool_calls')
            and isinstance(content, str) and bool(content.strip())
        )
        result['tail_is_final_answer'] = is_final
        result['last_final_answer_at'] = step_at if is_final else 0.0
        result['tail_is_error'] = is_error
        result['tail_is_canceled'] = is_canceled
        result['tail_awaiting_reply'] = (
            rec_type == 'USER_INPUT'
            or (rec_type == 'SYSTEM_MESSAGE' and rec.get('source') in {'SYSTEM', 'USER', 'USER_EXPLICIT', 'SYSTEM_SDK'})
            or rec_type == 'GENERIC'
            or (rec_type == 'PLANNER_RESPONSE' and status not in {'ERROR', 'CANCELED'}
                and (status == 'RUNNING' or (bool(rec.get('tool_calls')) and not _calls_ask_question(rec.get('tool_calls')))))
            or continued
        )
        return True
    return False


def _summary_step_count(summary):
    value = summary.get('step_count')
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _is_summary_stale_for_tail(summary, tail_info, *, transcript_mtime=0.0):
    if not tail_info.get('exists'):
        return False
    updated_at = summary.get('updated_at') or 0.0
    return bool(
        (updated_at > 0 and max(tail_info.get('tail_step_at') or 0.0, transcript_mtime) > updated_at + 2.0)
        or (_summary_step_count(summary) > 0 and tail_info.get('tail_step_index', -1) >= _summary_step_count(summary))
    )


def _tail_status_fields(summary, tail_info, *, transcript_mtime=0.0):
    stale = bool(summary and _is_summary_stale_for_tail(summary, tail_info, transcript_mtime=transcript_mtime))
    return {
        'tail_step_at': float(tail_info.get('tail_step_at') or 0.0),
        'tail_step_index': tail_info.get('tail_step_index', -1),
        'tail_is_error': bool(tail_info.get('tail_is_error')),
        'tail_is_canceled': bool(tail_info.get('tail_is_canceled')),
        'summary_stale': stale,
        'terminal_non_idle': bool(summary and not stale and summary.get('status') in {
            'CASCADE_RUN_STATUS_CANCELED', 'CASCADE_RUN_STATUS_ERROR', 'CASCADE_RUN_STATUS_FAILED'}),
    }


def _stale_unreplied_tail(fields, tail_info):
    return bool(fields['summary_stale'] and tail_info['tail_awaiting_reply']
                and not any(tail_info.get(key) for key in ('tail_is_final_answer', 'tail_is_error', 'tail_is_canceled')))


def _transcript_tail_is_final_answer(path):
    """Return True iff the latest non-checkpoint record is a completed final reply."""
    return inspect_transcript_tail(path)['tail_is_final_answer']


def _probe_children_map(conn, root_id, default_app, columns):
    """Collect non-killed descendant rows for `root_id` from a single summaries DB."""
    children_map = {}
    seen = {root_id}
    frontier = [root_id]
    for _ in range(4):
        if not frontier:
            break
        placeholders = ','.join('?' for _ in frontier)
        child_ids_from_parents = set()
        try:
            for prow in conn.execute(
                f'SELECT conversation_id, parent_id FROM conversation_parents WHERE parent_id IN ({placeholders})',
                tuple(frontier),
            ):
                if isinstance(prow[0], str) and UUID_RE.fullmatch(prow[0]):
                    child_ids_from_parents.add((prow[0], prow[1]))
        except sqlite3.Error:
            pass
        projection = f"SELECT {', '.join(columns)} FROM conversation_summaries"
        rows = conn.execute(
            f'{projection} WHERE parent_conversation_id IN ({placeholders})', frontier,
        ) if 'parent_conversation_id' in columns else ()
        next_frontier = []
        for row in rows:
            data = dict(row)
            ccid = data.get('conversation_id')
            pid = data.get('parent_conversation_id')
            if not isinstance(ccid, str) or not UUID_RE.fullmatch(ccid) or data.get('killed') or ccid in seen:
                continue
            seen.add(ccid)
            next_frontier.append(ccid)
            raw_agent = data.get('agent_name')
            raw_title = data.get('title')
            children_map.setdefault(pid, []).append({
                'cid': ccid,
                'status': data.get('status') or '',
                'not_fully_idle': bool(data.get('not_fully_idle')),
                'app': default_app,
                'agent_name': raw_agent.strip()[:80] if isinstance(raw_agent, str) else '',
                'title': raw_title.strip()[:120] if isinstance(raw_title, str) else '',
                'updated_at': _parse_timestamp(data.get('last_modified_time')) or 0.0,
            })
        missing = [(ccid, pid) for ccid, pid in child_ids_from_parents if ccid not in seen]
        if missing:
            pid_by_cid = dict(missing)
            for row in _summary_rows_by_id(conn, projection, pid_by_cid):
                data = dict(row)
                ccid = data.get('conversation_id')
                if not isinstance(ccid, str) or data.get('killed') or ccid in seen:
                    continue
                seen.add(ccid)
                next_frontier.append(ccid)
                raw_agent = data.get('agent_name')
                raw_title = data.get('title')
                children_map.setdefault(pid_by_cid[ccid], []).append({
                    'cid': ccid,
                    'status': data.get('status') or '',
                    'not_fully_idle': bool(data.get('not_fully_idle')),
                    'app': default_app,
                    'agent_name': raw_agent.strip()[:80] if isinstance(raw_agent, str) else '',
                    'title': raw_title.strip()[:120] if isinstance(raw_title, str) else '',
                    'updated_at': _parse_timestamp(data.get('last_modified_time')) or 0.0,
                })
        frontier = next_frontier
    return children_map


_TERMINAL_NON_RUNNING_STATUSES = frozenset({
    'CASCADE_RUN_STATUS_IDLE', 'CASCADE_RUN_STATUS_CANCELED',
    'CASCADE_RUN_STATUS_ERROR', 'CASCADE_RUN_STATUS_FAILED',
})
_CANCELING_STATUS = 'CASCADE_RUN_STATUS_CANCELING'
_STALE_NON_IDLE_GRACE_SECONDS = 15.0


def probe_conversation_status(native_id, transcript_path=None, gemini_home=None):
    """Probe single-conversation run status without full DB scan or immutable WAL fallback."""
    base = Path(gemini_home) if gemini_home else GEMINI_HOME
    valid_id = isinstance(native_id, str) and bool(UUID_RE.fullmatch(native_id))
    chosen = preferred_transcript(transcript_path) if transcript_path else None
    if chosen is None and valid_id:
        chosen = find_transcript(native_id, gemini_home=base)
    tail_info = inspect_transcript_tail(chosen) if chosen is not None else dict(_EMPTY_TAIL_INFO)
    try:
        transcript_mtime = chosen.stat().st_mtime if chosen is not None else 0.0
    except OSError:
        transcript_mtime = 0.0

    best_summary = None
    best_children = {}
    any_failed = False

    if valid_id:
        for app in APP_DIRS:
            db_path = base / app / 'conversation_summaries.db'
            try:
                info = db_path.lstat()
                if not stat.S_ISREG(info.st_mode):
                    continue
            except OSError:
                continue
            conn = _open_readonly_sqlite(db_path, timeout=0.5, allow_immutable_fallback=False)
            if conn is None:
                any_failed = True
                continue
            try:
                columns = _summary_columns(conn, (
                    'conversation_id', 'status', 'not_fully_idle', 'killed',
                    'last_modified_time', 'parent_conversation_id', 'agent_name', 'title', 'step_count',
                ))
                if 'conversation_id' not in columns:
                    any_failed = True
                    continue
                row = conn.execute(
                    f"SELECT {', '.join(columns)} FROM conversation_summaries WHERE conversation_id = ?",
                    (native_id,),
                ).fetchone()
                if row is None:
                    continue
                data = dict(row)
                if data.get('killed'):
                    continue
                updated_at = _parse_timestamp(data.get('last_modified_time')) or 0.0
                if best_summary is not None and best_summary.get('updated_at', 0.0) > updated_at:
                    continue
                status = data.get('status') or ''
                not_idle = bool(data.get('not_fully_idle'))
                local_children = {}
                if status != 'CASCADE_RUN_STATUS_RUNNING' and (
                    not_idle or status in {'', _CANCELING_STATUS}
                    or (status in _TERMINAL_NON_RUNNING_STATUSES and status != 'CASCADE_RUN_STATUS_IDLE')
                ):
                    local_children = _probe_children_map(conn, native_id, app, columns)
                best_summary = {
                    'step_count': _summary_step_count(data),
                    'status': status,
                    'not_fully_idle': not_idle,
                    'updated_at': updated_at,
                    'app_dir': app,
                }
                best_children = local_children
            except sqlite3.Error:
                any_failed = True
            finally:
                conn.close()

    fields = _tail_status_fields(best_summary, tail_info, transcript_mtime=transcript_mtime)
    if best_summary is not None:
        known = True
        status_unknown = False
        resolved = dict(best_summary)
        transcripts = {native_id: (chosen, 0.0)} if chosen is not None else None
        _resolve_summary_activity(
            native_id, resolved, best_children, transcripts=transcripts, now=time.time(), gemini_home=base,
        )
        running = bool(resolved.get('running'))
        idle = bool(resolved.get('idle'))
        if (
            resolved.get('status') == 'CASCADE_RUN_STATUS_IDLE'
            and resolved.get('not_fully_idle')
            and tail_info['tail_awaiting_reply']
        ):
            running = True
            idle = False
    elif any_failed:
        known = False
        status_unknown = True
        running = False
        idle = False
    else:
        known = False
        status_unknown = False
        running = False
        idle = not tail_info['tail_awaiting_reply']

    if _stale_unreplied_tail(fields, tail_info):
        idle = False

    return {
        **fields,
        'known': bool(known),
        'running': bool(running),
        'idle': bool(idle),
        'status_unknown': bool(status_unknown),
        'tail_is_final_answer': bool(tail_info['tail_is_final_answer']),
        'last_final_answer_at': float(tail_info['last_final_answer_at']),
        'tail_awaiting_reply': bool(tail_info['tail_awaiting_reply']),
        'has_transcript': bool(tail_info['exists']),
    }


def _resolve_summary_activity(cid, summary, children_map, transcripts=None, now=None, gemini_home=None):
    status = summary.get('status', '') or ''
    not_idle = bool(summary.get('not_fully_idle', False))
    summary['status'] = status
    summary['not_fully_idle'] = not_idle
    parent_running = status == 'CASCADE_RUN_STATUS_RUNNING' or (
        not_idle and _has_active_background_work(
            cid, children_map, transcripts=transcripts, now=now, gemini_home=gemini_home,
        )
    )
    subagent_activity_at = 0.0
    active_subagents = []
    root_path = None
    root_ctx = None
    for child in _collect_descendants(cid, children_map):
        agent_name = child.get('agent_name') or ''
        if _is_monitor_agent(agent_name):
            continue
        desc_updated_at = float(child.get('updated_at') or 0.0)
        child_running = child.get('status') == 'CASCADE_RUN_STATUS_RUNNING'
        child_not_idle = bool(child.get('not_fully_idle'))
        desc_path = None
        if child_running or child_not_idle or parent_running:
            desc_path = _descendant_transcript(child['cid'], child.get('app'), gemini_home=gemini_home)
            if desc_path is not None:
                try:
                    desc_mtime = desc_path.stat().st_mtime
                except OSError:
                    desc_mtime = 0.0
                if desc_mtime > desc_updated_at:
                    desc_updated_at = desc_mtime
        if desc_updated_at > subagent_activity_at:
            subagent_activity_at = desc_updated_at

        if child_running:
            is_active = True
        elif child_not_idle and desc_path is not None:
            if root_ctx is None:
                if root_path is None:
                    root_path = _resolve_root_transcript(cid, transcripts=transcripts, gemini_home=gemini_home)
                root_ctx = _root_turn_context(root_path) if root_path is not None else {}
            is_active = _descendant_bg_active(child, desc_path, root_ctx or None, now=now)
        else:
            is_active = False
        if is_active:
            step_summary, step_ts = _latest_subagent_step(desc_path) if desc_path is not None else ('', 0.0)
            if step_ts > desc_updated_at:
                desc_updated_at = step_ts
            if desc_updated_at > subagent_activity_at:
                subagent_activity_at = desc_updated_at
            active_subagents.append({
                'id': child['cid'][:8],
                'name': agent_name or child.get('title') or '子代理',
                'summary': step_summary,
                'updated_at': desc_updated_at,
            })

    idle = False
    if not parent_running and not active_subagents:
        if status in _TERMINAL_NON_RUNNING_STATUSES:
            idle = True
        elif status in {'', _CANCELING_STATUS}:
            # CLI sessions can exit without updating the summary back to IDLE.
            if root_path is None:
                root_path = _resolve_root_transcript(cid, transcripts=transcripts, gemini_home=gemini_home)
            tail = inspect_transcript_tail(root_path)
            if not tail['tail_awaiting_reply']:
                if status == '' and not not_idle and tail['tail_is_final_answer']:
                    idle = True
                else:
                    transcript_mtime = 0.0
                    if root_path is not None:
                        try:
                            transcript_mtime = root_path.stat().st_mtime
                        except OSError:
                            pass
                    last_activity = max(summary.get('updated_at') or 0.0, subagent_activity_at,
                                        transcript_mtime, tail['tail_step_at'])
                    current_time = time.time() if now is None else now
                    idle = last_activity > 0 and current_time - last_activity >= _STALE_NON_IDLE_GRACE_SECONDS

    summary['running'] = parent_running or bool(active_subagents)
    summary['idle'] = idle
    if subagent_activity_at > 0:
        summary['subagent_activity_at'] = subagent_activity_at
    if active_subagents:
        active_subagents.sort(key=lambda s: (s.get('updated_at') or 0.0, s.get('name') or '', s['id']), reverse=True)
        summary['active_subagents'] = active_subagents[:6]
    else:
        summary['active_subagents'] = []


def conversation_has_active_background_work(native_session_id, transcript_path=None, gemini_home=None, *, now=None):
    """Return True if a Stop(fullyIdle=False) conversation still has real active background work.

    Returns True conservatively when neither transcript nor summary DB record exists yet.
    """
    base = Path(gemini_home) if gemini_home else GEMINI_HOME
    valid_id = isinstance(native_session_id, str) and bool(UUID_RE.fullmatch(native_session_id))
    chosen = preferred_transcript(transcript_path) if transcript_path else None
    if chosen is None and valid_id:
        chosen = find_transcript(native_session_id, gemini_home=base)
    summaries, _subagents, children_map = _scan_desktop_summaries(base) if valid_id else ({}, set(), {})
    in_db = valid_id and (native_session_id in summaries or native_session_id in children_map)
    if chosen is None and not in_db:
        return True
    effective_now = time.time() if now is None else now
    return _has_active_background_work(
        native_session_id if valid_id else None,
        children_map,
        transcripts={native_session_id: (chosen, 0.0)} if (valid_id and chosen is not None) else None,
        now=effective_now,
        gemini_home=base,
        root_transcript=chosen,
    )


def desktop_summaries(gemini_home=None):
    """Read Antigravity's conversation_summaries.db across app data dirs (read only).

    Returns `(summaries_by_id, subagent_ids)`. Subagents (nested, named agents,
    child conversations, or killed/non-user cascades) are collected in
    `subagent_ids` and never included in `summaries_by_id`.
    """
    base = Path(gemini_home) if gemini_home else GEMINI_HOME
    summaries, subagents, children_map, failed_apps, present_apps = _scan_desktop_summaries_with_health(base)
    now = time.time()
    for cid, summary in summaries.items():
        _resolve_summary_activity(cid, summary, children_map, transcripts=None, now=now, gemini_home=base)
    return summaries, subagents


def is_conversation_archived(native_id, *, gemini_home=None):
    """Return True when a local Antigravity annotation file already marks `native_id` archived."""
    if not isinstance(native_id, str) or not UUID_RE.fullmatch(native_id.strip()):
        return False
    cid = native_id.strip().lower()
    base = Path(gemini_home) if gemini_home else GEMINI_HOME
    for app in APP_DIRS:
        ann_path = base / app / 'annotations' / f'{cid}.pbtxt'
        try:
            st = ann_path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > 256 * 1024:
                continue
        except OSError:
            continue
        _ts, _title, archived = _read_annotation_cached(str(ann_path), st)
        if archived:
            return True
    return False


def _read_annotation_cached(ann_path_str, st):
    """Read `(view_ts, title, archived)` from an annotation `.pbtxt` file using `_annotation_cache`."""
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _lock:
        hit, cached = _lru_get(_annotation_cache, ann_path_str)
    if hit and cached[0] == stamp:
        return cached[1]
    ts = None
    file_title = None
    file_archived = False
    try:
        raw = Path(ann_path_str).read_text(encoding='utf-8', errors='replace')
        match = ANNOTATION_VIEW_TIME_RE.search(raw)
        if match:
            secs = int(match.group(1))
            nanos = int(match.group(2) or 0)
            if secs > 0:
                ts = secs + (nanos / 1_000_000_000.0)
        if ANNOTATION_ARCHIVED_RE.search(raw):
            file_archived = True
        m_title = ANNOTATION_TITLE_RE.search(raw)
        if m_title and m_title.group(1).strip():
            file_title = m_title.group(1).replace('\\"', '"').replace('\\\\', '\\').strip()[:200]
    except (OSError, ValueError):
        ts = None
    val = (ts, file_title, file_archived)
    with _lock:
        _lru_set(_annotation_cache, ann_path_str, (stamp, val), _ANNOTATION_CACHE_MAX)
    return val


_ANN_FULL_SCAN_MIN_INTERVAL = 10.0
_COLD_SHARD_SIZE = 16
_UNREAD_ANN_SHARD_SIZE = 16


def _scan_single_app_annotations(base, app, *, prev_anns=None):
    """Scan `<base>/<app>/annotations/*.pbtxt` and return `{cid: (path_str, stamp, ts, title, archived)}`."""
    result = {}
    ann_dir = base / app / 'annotations'
    try:
        with os.scandir(ann_dir) as it:
            entries = list(it)
    except OSError:
        return result
    for entry in entries:
        name = entry.name
        if not name.endswith('.pbtxt'):
            continue
        cid = name[:-6]
        if not UUID_RE.fullmatch(cid):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode) or st.st_size > 256 * 1024:
                continue
        except OSError:
            continue
        stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        prev = (prev_anns or {}).get(cid)
        if prev is not None and prev[0] == entry.path and prev[1] == stamp:
            result[cid] = prev
            continue
        ts, file_title, file_archived = _read_annotation_cached(entry.path, st)
        result[cid] = (entry.path, stamp, ts, file_title, file_archived)
    return result


def _scan_annotations(base):
    """Read `(view_times, meta_by_cid)` from `<base>/<app>/annotations/<uuid>.pbtxt` in one cached pass."""
    view_times = {}
    meta_by_cid = {}
    for app in APP_DIRS:
        for cid, (_path, _stamp, ts, file_title, file_archived) in _scan_single_app_annotations(base, app).items():
            if isinstance(ts, (int, float)) and ts > view_times.get(cid, 0.0):
                view_times[cid] = ts
            prev_title, prev_archived = meta_by_cid.get(cid, (None, False))
            meta_by_cid[cid] = (
                prev_title if prev_title is not None else file_title,
                bool(prev_archived or file_archived),
            )
    return view_times, meta_by_cid


def _annotation_view_times(base):
    """Read `last_user_view_time` from `<base>/<app>/annotations/<uuid>.pbtxt` (cached by mtime/size)."""
    view_times, _ = _scan_annotations(base)
    return view_times


_EMPTY_TAIL_INFO = {
    'exists': False,
    'tail_is_final_answer': False,
    'last_final_answer_at': 0.0,
    'tail_awaiting_reply': False,
    'tail_step_at': 0.0,
    'tail_step_index': -1,
    'tail_is_error': False,
    'tail_is_canceled': False,
}

_EMPTY_CONTEXT_INFO = {
    'context_tokens': 0,
    'context_limit': 512000,
    'compaction_count': 0,
    'last_compaction_step': None,
    'last_compaction_at': None,
    'compactions': (),
    'checkpoint_at_tail': False,
    'last_non_checkpoint_at': None,
}


def _empty_transcript_meta(*, exists=False):
    tail = dict(_EMPTY_TAIL_INFO)
    tail['exists'] = bool(exists)
    ctx = dict(_EMPTY_CONTEXT_INFO)
    ctx['compactions'] = []
    return {
        'is_subagent': False,
        'first_title': None,
        'first_ts': None,
        'stats': {},
        'context': ctx,
        'tail_info': tail,
        'bg_tasks': {},
    }


def _parse_tail_records_from_bytes(data, *, skip_first_partial=False):
    last_nl = data.rfind(b'\n')
    if last_nl >= 0:
        chunk = data[:last_nl + 1]
    elif not skip_first_partial:
        chunk = data
    else:
        return []
    lines = chunk.splitlines()
    if skip_first_partial and lines:
        lines = lines[1:]
    records = []
    for raw in lines:
        if not raw.strip():
            continue
        try:
            record = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _finalize_turn_metrics(by_step, turn_start_ts, last_step_ts):
    result = {}
    if isinstance(turn_start_ts, float) and turn_start_ts > 0:
        result['turn_started_at'] = turn_start_ts
    if by_step:
        tot_in = sum(u['input_tokens'] for u in by_step.values())
        tot_cr = sum(u['cache_read_tokens'] for u in by_step.values())
        tot_out = sum(u['output_tokens'] for u in by_step.values())
        total = tot_in + tot_cr + tot_out
        result['last_turn_tokens'] = total
        result['last_turn_usage'] = {
            'total_tokens': total,
            'input_tokens': tot_in,
            'cache_read_tokens': tot_cr,
            'cache_write_tokens': 0,
            'output_tokens': tot_out,
            'steps': len(by_step),
        }
    if (
        isinstance(turn_start_ts, float)
        and isinstance(last_step_ts, float)
        and last_step_ts >= turn_start_ts
    ):
        delta_ms = round((last_step_ts - turn_start_ts) * 1000)
        if 0 <= delta_ms <= 24 * 3600 * 1000:
            result['last_turn_duration_ms'] = int(delta_ms)
    return result


def _compute_transcript_meta(chosen, st):
    """Compute all discovery metadata for `chosen` in a single file open."""
    if st.st_size <= 0:
        return _empty_transcript_meta(exists=True)

    is_subagent = False
    found_title = None
    found_ts = None
    recent_compactions = deque(maxlen=5)
    pending_compactions = deque(maxlen=5)
    context_val = None
    compaction_count = 0
    checkpoint_at_tail = False
    last_non_checkpoint_at = None
    context_stopped = False

    by_step = {}
    turn_start_ts = None
    last_step_ts = None

    tail_info = dict(_EMPTY_TAIL_INFO)
    tail_info['exists'] = True
    bg_tasks = {}

    def _process_line(idx, raw, *, track_stats):
        nonlocal is_subagent, found_title, found_ts
        nonlocal context_val, compaction_count, checkpoint_at_tail, last_non_checkpoint_at, context_stopped
        nonlocal by_step, turn_start_ts, last_step_ts
        ends_nl = raw.endswith(b'\n')
        if not ends_nl:
            context_stopped = True
        try:
            record = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(record, dict):
            return
        if idx == 0 and ends_nl and len(raw) <= 256 * 1024:
            if (
                record.get('step_index') == 0
                and record.get('source') != 'USER_EXPLICIT'
                and not _record_has_board_initiation(record)
            ):
                is_subagent = True
        elif idx < 10 and is_subagent and _record_has_board_initiation(record):
            is_subagent = False
        if found_title is None and idx < 30:
            followup, _ = _record_board_followup(record)
            if followup is not None:
                title = _clean_board_title(followup)
                if title:
                    found_title = title
            elif record.get('type') == 'USER_INPUT' and record.get('source') == 'USER_EXPLICIT':
                text = clean_automatic_title(clean_user_input(record.get('content')))
                if text:
                    found_title = text.splitlines()[0][:120]
        if found_ts is None and idx < 15:
            ts = _parse_timestamp(record.get('created_at'))
            if ts is not None:
                found_ts = ts
        if not context_stopped:
            context_val, checkpoint = _observe_context(record, context_val, pending_compactions)
            checkpoint_at_tail = checkpoint is not None
            if checkpoint is not None:
                recent_compactions.append(checkpoint)
                compaction_count += 1
            else:
                last_non_checkpoint_at = record.get('created_at') or record.get('timestamp') or last_non_checkpoint_at
        if track_stats:
            if _is_auto_nudge_content(record.get('content')):
                return
            is_user_boundary = (
                (record.get('type') == 'USER_INPUT' and record.get('source') == 'USER_EXPLICIT')
                or _record_board_followup(record)[0] is not None
            )
            if not is_user_boundary and record.get('type') == 'GENERIC':
                if _parse_board_question_answer(record.get('content'), record=record) or _parse_desktop_question_answer(record, None):
                    is_user_boundary = True
            if is_user_boundary:
                by_step = {}
                turn_start_ts = _parse_timestamp(record.get('created_at'))
                last_step_ts = None
                return
            if record.get('type') == 'PLANNER_RESPONSE' and record.get('source') == 'MODEL':
                step_ts = _parse_timestamp(record.get('created_at'))
                if step_ts is not None and (last_step_ts is None or step_ts >= last_step_ts):
                    last_step_ts = step_ts
                step_idx = record.get('step_index')
                usage = _extract_step_usage(record)
                if isinstance(step_idx, int) and usage is not None:
                    by_step[step_idx] = usage

    with chosen.open('rb') as stream:
        if st.st_size <= 4 * 1024 * 1024:
            data = stream.read()
            size = len(data)
            if size == 0:
                return _empty_transcript_meta(exists=True)
            pos = 0
            idx = 0
            while pos < size:
                nl = data.find(b'\n', pos)
                if nl < 0:
                    _process_line(idx, data[pos:], track_stats=True)
                    break
                _process_line(idx, data[pos:nl + 1], track_stats=True)
                pos = nl + 1
                idx += 1
            _read_transcript_tail(chosen, tail_info)
            if not is_subagent:
                bg_off = max(0, size - _BG_TASK_TAIL_BYTES)
                bg_chunk = data[bg_off:]
                if b'background task with task id:' in bg_chunk:
                    bg_recs = _parse_tail_records_from_bytes(bg_chunk, skip_first_partial=(bg_off > 0))
                    bg_tasks = _active_background_tasks_from_records(bg_recs, chosen, is_subagent=False)
        else:
            pos = 0
            turn_cutoff = max(0, st.st_size - 4 * 1024 * 1024)
            for idx, raw in enumerate(stream):
                _process_line(idx, raw, track_stats=(pos > turn_cutoff))
                pos += len(raw)
            actual_size = pos
            _read_transcript_tail(chosen, tail_info)
            if not is_subagent:
                bg_off = max(0, actual_size - _BG_TASK_TAIL_BYTES)
                stream.seek(bg_off)
                bg_chunk = stream.read()
                if b'background task with task id:' in bg_chunk:
                    bg_recs = _parse_tail_records_from_bytes(bg_chunk, skip_first_partial=(bg_off > 0))
                    bg_tasks = _active_background_tasks_from_records(bg_recs, chosen, is_subagent=False)

    latest = recent_compactions[-1] if recent_compactions else {}
    context_dict = {
        'context_tokens': context_val or 0,
        'context_limit': 512000,
        'compaction_count': compaction_count,
        'last_compaction_step': latest.get('step_index'),
        'last_compaction_at': latest.get('timestamp'),
        'compactions': list(recent_compactions),
        'checkpoint_at_tail': checkpoint_at_tail,
        'last_non_checkpoint_at': _parse_timestamp(last_non_checkpoint_at),
    }
    stats_dict = _finalize_turn_metrics(by_step, turn_start_ts, last_step_ts)
    return {
        'is_subagent': is_subagent,
        'first_title': found_title,
        'first_ts': found_ts,
        'stats': stats_dict,
        'context': context_dict,
        'tail_info': tail_info,
        'bg_tasks': bg_tasks,
    }


def _inspect_transcript_meta(chosen, st=None):
    """Return cached transcript metadata dict for `chosen` with 0 extra stats/opens/deepcopy on hit."""
    if chosen is None:
        return _empty_transcript_meta(exists=False)
    if st is None:
        try:
            st = os.stat(str(chosen))
        except OSError:
            return _empty_transcript_meta(exists=False)
    key = str(chosen)
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _lock:
        hit, cached = _lru_get(_transcript_meta_by_path, key)
    if hit and cached[0] == stamp:
        return cached[1]
    try:
        meta = _compute_transcript_meta(chosen, st)
    except OSError:
        return _empty_transcript_meta(exists=False)
    with _lock:
        _lru_set(_transcript_meta_by_path, key, (stamp, meta), _TRANSCRIPT_META_CACHE_MAX)
    return meta


def _build_session_item(cid, summary, chosen, mtime, meta, view_ts, ann_title, ann_archived, failed_apps, now):
    """Build a board discovery item dict. Returns `(item_or_None, is_ignored_bg)`."""
    prompt_title = meta['first_title'] if chosen is not None else None
    summary_title = summary.get('summary_title')
    if not summary and not prompt_title:
        return None, False
    effective_title = summary_title or prompt_title or ann_title or 'Antigravity 任务'
    if is_ignored_background_session(
        title=effective_title,
        extra_titles=(ann_title, prompt_title),
        prompt=prompt_title,
    ):
        tail_info = meta['tail_info'] if chosen is not None else _EMPTY_TAIL_INFO
        bg_running = bool(summary.get('running')) or (
            summary.get('status') == 'CASCADE_RUN_STATUS_IDLE'
            and summary.get('not_fully_idle')
            and tail_info['tail_awaiting_reply']
        ) or (not summary and tail_info['tail_awaiting_reply'])
        if not ann_archived and not bg_running and (bool(summary.get('idle')) or not summary):
            with _lock:
                _lru_set(_unarchived_bg_ids, cid, None, _UNARCHIVED_BG_IDS_MAX)
        return None, True
    created_at = (meta['first_ts'] if chosen is not None else None) or summary.get('prompt_at') or summary.get('updated_at') or mtime
    updated_at = max(summary.get('updated_at') or 0.0, mtime or 0.0, created_at or 0.0)
    stats = meta['stats'] if chosen is not None else {}
    context = meta['context'] if chosen is not None else {}
    activity_at = updated_at
    if context.get('checkpoint_at_tail'):
        activity_at = max(created_at, context.get('last_non_checkpoint_at') or 0.0)
    tail_info = meta['tail_info'] if chosen is not None else _EMPTY_TAIL_INFO
    app_dir = next((name for name in APP_DIRS if chosen is not None and name in chosen.parts), None) or summary.get('app_dir')
    status_unknown = bool(not summary and (app_dir in failed_apps or (not app_dir and bool(failed_apps))))
    if status_unknown:
        running = False
        idle = False
    elif summary:
        running = bool(summary.get('running'))
        idle = bool(summary.get('idle'))
        if (
            summary.get('status') == 'CASCADE_RUN_STATUS_IDLE'
            and summary.get('not_fully_idle')
            and tail_info['tail_awaiting_reply']
        ):
            running = True
            idle = False
    else:
        running = False
        idle = not tail_info['tail_awaiting_reply']
    bg_tasks = _format_active_background_tasks(chosen, meta['bg_tasks'], now=now) if chosen is not None else []
    if (
        running
        and summary.get('status') == 'CASCADE_RUN_STATUS_IDLE'
        and summary.get('not_fully_idle')
        and not summary.get('active_subagents')
        and chosen is not None
        and not bg_tasks
        and tail_info['tail_is_final_answer']
    ):
        last_activity = max(float(updated_at or 0.0), float(summary.get('subagent_activity_at') or 0.0))
        if now - last_activity >= 15.0:
            running = False
            idle = True
    fields = _tail_status_fields(summary, tail_info, transcript_mtime=mtime or 0.0)
    if _stale_unreplied_tail(fields, tail_info):
        idle = False
    item = {
        **fields,
        'native_session_id': cid,
        'title': effective_title,
        'annotation_title': ann_title,
        'summary_title': summary_title,
        'transcript_title': prompt_title,
        'cwd': summary.get('cwd'),
        'created_at': created_at,
        'updated_at': updated_at,
        'activity_at': activity_at,
        'prompt_at': summary.get('prompt_at'),
        'last_view_at': view_ts,
        'running': running,
        'idle': idle,
        'summary_known': bool(summary),
        'status_unknown': bool(status_unknown),
        'tail_is_final_answer': bool(tail_info['tail_is_final_answer']),
        'last_final_answer_at': float(tail_info['last_final_answer_at']),
        'tail_awaiting_reply': bool(tail_info['tail_awaiting_reply']),
        'archived': bool(ann_archived),
        'transcript_path': str(chosen) if chosen is not None else None,
        'app_dir': app_dir,
        **stats,
        **{key: context[key] for key in CONTEXT_SESSION_FIELDS if key in context},
    }
    sub_act = summary.get('subagent_activity_at') or 0.0
    if item['running'] and bg_tasks:
        for bgt in bg_tasks:
            bts = float(bgt.get('updated_at') or 0.0)
            if bts > sub_act:
                sub_act = bts
    if sub_act > 0:
        item['subagent_activity_at'] = sub_act
    if item['running']:
        merged_subs = list(summary.get('active_subagents') or [])
        seen_ids = {s.get('id') for s in merged_subs if isinstance(s, dict) and s.get('id')}
        for bgt in bg_tasks:
            if bgt.get('id') not in seen_ids:
                merged_subs.append(bgt)
                seen_ids.add(bgt.get('id'))
        item['active_subagents'] = merged_subs[:6]
    else:
        item['active_subagents'] = []
    return item, False


def discover_sessions(gemini_home=None):
    """Discover human Antigravity conversations from summaries DBs and brain transcripts.

    Returns `(sessions, subagent_ids)` where `sessions` is a list of metadata
    dicts sorted oldest-to-newest and `subagent_ids` is the set of native UUIDs
    proven to belong to subagents.
    """
    base = Path(gemini_home) if gemini_home else GEMINI_HOME
    summaries, subagents, children_map, failed_apps, present_apps = _scan_desktop_summaries_with_health(base)
    view_times, ann_meta = _scan_annotations(base)
    transcripts = {}
    meta_by_cid = {}
    for app in APP_DIRS:
        brain = base / app / 'brain'
        try:
            with os.scandir(brain) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            cid = entry.name
            if not UUID_RE.fullmatch(cid) or cid in subagents:
                continue
            logs = Path(entry.path) / '.system_generated' / 'logs'
            chosen, st = _preferred_transcript_with_stat(logs)
            if chosen is None:
                continue
            meta = _inspect_transcript_meta(chosen, st)
            if meta['is_subagent']:
                subagents.add(cid)
                summaries.pop(cid, None)
                transcripts.pop(cid, None)
                meta_by_cid.pop(cid, None)
                continue
            mtime = st.st_mtime
            prev = transcripts.get(cid)
            if prev is None or mtime > prev[1]:
                transcripts[cid] = (chosen, mtime)
                meta_by_cid[cid] = meta
                with _lock:
                    _lru_set(_paths, cid, chosen, _PATHS_CACHE_MAX)

    now = time.time()
    for cid, summary in summaries.items():
        _resolve_summary_activity(cid, summary, children_map, transcripts=transcripts, now=now, gemini_home=base)

    sessions = []
    for cid in sorted(set(summaries) | set(transcripts)):
        if cid in subagents:
            continue
        summary = summaries.get(cid) or {}
        chosen, mtime = transcripts.get(cid, (None, 0.0))
        meta = meta_by_cid.get(cid)
        if chosen is not None and meta is None:
            meta = _inspect_transcript_meta(chosen)
        ann_title, ann_archived = ann_meta.get(cid, (None, False))
        item, is_bg = _build_session_item(
            cid, summary, chosen, mtime, meta, view_times.get(cid), ann_title, ann_archived, failed_apps, now,
        )
        if is_bg:
            subagents.add(cid)
            continue
        if item is not None:
            sessions.append(item)
    sessions.sort(key=lambda row: (row.get('updated_at') or 0.0, row['native_session_id']))
    return sessions, subagents


@dataclass
class DeltaResult:
    full: bool
    items: list
    new_subagents: set
    all_native_ids: KeysView  # read-only membership view of the current discovery index
    promoted_subagents: set = field(default_factory=set)


def _dir_mtime_ns(path):
    try:
        return os.stat(str(path)).st_mtime_ns
    except OSError:
        return None


@lru_cache(maxsize=64)
def _cached_realpath(path_str):
    try:
        return os.path.realpath(path_str)
    except OSError:
        return os.path.abspath(path_str)


def _resolve_gemini_home_key(gemini_home=None):
    base = Path(gemini_home) if gemini_home else GEMINI_HOME
    return _cached_realpath(str(base)), base


class AntigravityDiscoveryIndex:
    """Per-`gemini_home` O(Δ) discovery index for Antigravity sessions."""

    def __init__(self, base):
        self.base = Path(base)
        self._lock = threading.Lock()
        self.initialized = False
        self.dirty_cids = set()
        self.app_db_stamps = {}
        self.app_summaries = {}
        self.app_subagents = {}
        self.app_pbc = {}
        self.app_child_rows = {}
        self.app_cursors = {}
        self.app_failed = set()
        self.app_present = set()
        self.brain_dir_stamps = {}
        self.ann_dir_stamps = {}
        self._ann_last_full_scan_at = {}
        self.brain_cids_by_app = {}
        self.app_transcripts = {}
        self.app_anns = {}
        self.transcript_by_cid = {}
        self.ann_by_cid = {}
        self.db_subagents = set()
        self.transcript_subagents = set()
        self.subagents = set()
        self.records = {}
        self.running_cids = set()
        self._cold_ring = OrderedDict()
        self._annotation_ring = OrderedDict()
        self._merged_summaries = {}
        self._parent_by_child = {}
        self._children_map = {}
        self._child_parent_by_cid = {}

    def _merge_ann_for_cid(self, cid):
        view_ts = None
        ann_title = None
        ann_archived = False
        for app in APP_DIRS:
            entry = self.app_anns.get(app, {}).get(cid)
            if entry is None:
                continue
            _, _stamp, ts, title, archived = entry
            if isinstance(ts, (int, float)) and (view_ts is None or ts > view_ts):
                view_ts = ts
            if ann_title is None and title is not None:
                ann_title = title
            if archived:
                ann_archived = True
        if view_ts is None and ann_title is None and not ann_archived:
            self.ann_by_cid.pop(cid, None)
            return None, None, False
        self.ann_by_cid[cid] = (view_ts, ann_title, ann_archived)
        return view_ts, ann_title, ann_archived

    def _add_ancestors(self, cid, out_set):
        cur = cid
        seen = {cur}
        for _ in range(8):
            parent = self._parent_by_child.get(cur) or self._child_parent_by_cid.get(cur)
            if not parent or parent in seen:
                break
            seen.add(parent)
            out_set.add(parent)
            cur = parent

    def _sync_annotation_ring(self, cid):
        if cid in self.records and any(cid in self.app_anns[app] for app in APP_DIRS):
            self._annotation_ring.setdefault(cid, None)
        else:
            self._annotation_ring.pop(cid, None)

    def _refresh_annotation(self, cid, scanned_apps, *, known_only=False):
        changed = False
        for app in APP_DIRS:
            if app in scanned_apps or self.ann_dir_stamps.get(app) is None:
                continue
            anns = self.app_anns[app]
            before = anns.get(cid)
            if before is None and known_only:
                continue
            path = before[0] if before is not None else str(self.base / app / 'annotations' / f'{cid}.pbtxt')
            try:
                info = os.lstat(path)
            except OSError:
                info = None
            if info is None or not stat.S_ISREG(info.st_mode) or info.st_size > 256 * 1024:
                if before is not None:
                    anns.pop(cid, None)
                    changed = True
                continue
            stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
            if before is None or before[1] != stamp:
                anns[cid] = (path, stamp, *_read_annotation_cached(path, info))
                changed = True
        if changed:
            self._sync_annotation_ring(cid)
        return changed

    def _remove_record(self, cid):
        self.records.pop(cid, None)
        self.running_cids.discard(cid)
        self._sync_cold_ring(cid)
        self._annotation_ring.pop(cid, None)
        self.transcript_by_cid.pop(cid, None)

    def _sync_cold_ring(self, cid):
        # A brain directory can appear before the host creates its first transcript.
        if cid not in self.subagents and (
            cid in self.records or any(cid in ids for ids in self.brain_cids_by_app.values())
        ):
            self._cold_ring.setdefault(cid, None)
        else:
            self._cold_ring.pop(cid, None)

    @staticmethod
    def _rotate(ring, limit):
        batch = tuple(islice(ring, limit))
        for cid in batch:
            ring.move_to_end(cid)
        return batch

    def _refresh_summary_app(self, app, previous=None):
        result = _read_app_summary_db(self.base, app, previous)
        self.app_cursors[app] = result.cursor
        if result.failed:
            self.app_failed.add(app)
        else:
            self.app_failed.discard(app)
        if result.present:
            self.app_present.add(app)
        else:
            self.app_present.discard(app)

        affected = result.affected
        parent_subs = set(result.parent_subagents) if affected is None else result.parent_subagents & affected
        summaries, subagents, children = _project_summary_rows(result.rows, app, parent_subs, result.parents)
        previous_sums = self.app_summaries.setdefault(app, {})
        previous_subs = self.app_subagents.setdefault(app, set())
        previous_parents = self.app_pbc.setdefault(app, {})
        previous_children = self.app_child_rows.setdefault(app, {})
        if affected is None:
            affected = (previous_sums.keys() | previous_subs | previous_parents.keys() | previous_children.keys()
                        | summaries.keys() | subagents | result.parents.keys() | children.keys())
        changed = set()
        for cid in affected:
            if (cid in previous_subs) != (cid in subagents):
                changed.add(cid)
                if cid in subagents:
                    previous_subs.add(cid)
                else:
                    previous_subs.discard(cid)
            for old, current in ((previous_sums, summaries), (previous_parents, result.parents),
                                 (previous_children, children)):
                value = current.get(cid)
                if old.get(cid) != value:
                    changed.add(cid)
                    if value is None:
                        old.pop(cid, None)
                    else:
                        old[cid] = value
        return changed

    def _refresh_merged_summaries(self, touched):
        # Capture ancestors before reparenting so the old branch is refreshed too.
        affected = set(touched)
        for cid in touched:
            self._add_ancestors(cid, affected)

        sums, subs, parents, children = _merge_app_summaries(
            {app: {cid: row for cid in touched if (row := self.app_summaries[app].get(cid)) is not None}
             for app in APP_DIRS},
            {app: self.app_subagents[app] & touched for app in APP_DIRS},
            {app: {cid: row for cid in touched if (row := self.app_pbc[app].get(cid)) is not None}
             for app in APP_DIRS},
            {app: {cid: row for cid in touched if (row := self.app_child_rows[app].get(cid)) is not None}
             for app in APP_DIRS},
        )
        new_subagents = subs - self.subagents
        promoted = (self.db_subagents & touched) - subs - self.transcript_subagents
        for cid in touched:
            self._merged_summaries.pop(cid, None)
            self._parent_by_child.pop(cid, None)
            if cid in subs:
                self.db_subagents.add(cid)
                self.subagents.add(cid)
                self._remove_record(cid)
            else:
                self.db_subagents.discard(cid)
                if cid not in self.transcript_subagents:
                    self.subagents.discard(cid)
            prev_parent = self._child_parent_by_cid.pop(cid, None)
            if prev_parent is not None:
                siblings = self._children_map[prev_parent]
                siblings.pop(cid, None)
                if not siblings:
                    self._children_map.pop(prev_parent)
        self._merged_summaries.update(sums)
        self._parent_by_child.update(parents)
        for parent, rows in children.items():
            members = self._children_map.setdefault(parent, {})
            for row in rows:
                members[row['cid']] = row
                self._child_parent_by_cid[row['cid']] = parent
        for cid in touched:
            self._add_ancestors(cid, affected)
        return affected, new_subagents, promoted

    def _cold_scan(self):
        self.app_db_stamps = {}
        self.app_summaries = {}
        self.app_subagents = {}
        self.app_pbc = {}
        self.app_child_rows = {}
        self.app_cursors = {}
        self.app_failed = set()
        self.app_present = set()
        self.brain_dir_stamps = {}
        self.ann_dir_stamps = {}
        self._ann_last_full_scan_at = {}
        self.brain_cids_by_app = {}
        self.app_transcripts = {}
        self.app_anns = {}
        self.transcript_by_cid = {}
        self.ann_by_cid = {}
        self.transcript_subagents = set()
        self.records = {}
        self.running_cids = set()
        self._cold_ring = OrderedDict()
        self._annotation_ring = OrderedDict()
        self.dirty_cids.clear()

        for app in APP_DIRS:
            db_path = self.base / app / 'conversation_summaries.db'
            self.app_db_stamps[app] = db_and_wal_signature(db_path)
            self._refresh_summary_app(app)

            ann_dir = self.base / app / 'annotations'
            self.ann_dir_stamps[app] = _dir_mtime_ns(ann_dir)
            self.app_anns[app] = _scan_single_app_annotations(self.base, app) if self.ann_dir_stamps[app] is not None else {}
            self._ann_last_full_scan_at[app] = time.monotonic()

            brain_dir = self.base / app / 'brain'
            self.brain_dir_stamps[app] = _dir_mtime_ns(brain_dir)
            brain_cids = set()
            if self.brain_dir_stamps[app] is not None:
                try:
                    with os.scandir(brain_dir) as it:
                        for entry in it:
                            if UUID_RE.fullmatch(entry.name):
                                brain_cids.add(entry.name)
                except OSError:
                    pass
            self.brain_cids_by_app[app] = brain_cids
            self.app_transcripts[app] = {}

        merged_sums, db_subs, pbc, children_map = _merge_app_summaries(
            self.app_summaries, self.app_subagents, self.app_pbc, self.app_child_rows,
        )
        self._merged_summaries = merged_sums
        self.db_subagents = db_subs
        self._parent_by_child = pbc
        self._children_map = {parent: {row['cid']: row for row in rows} for parent, rows in children_map.items()}
        self._child_parent_by_cid = {cid: parent for parent, children in self._children_map.items() for cid in children}
        self.subagents = set(db_subs)

        meta_by_cid = {}
        for app in APP_DIRS:
            brain_dir = self.base / app / 'brain'
            for cid in self.brain_cids_by_app[app]:
                if cid in self.subagents:
                    continue
                logs = brain_dir / cid / '.system_generated' / 'logs'
                chosen, st = _preferred_transcript_with_stat(logs)
                if chosen is None:
                    continue
                meta = _inspect_transcript_meta(chosen, st)
                if meta['is_subagent']:
                    self.transcript_subagents.add(cid)
                    self.subagents.add(cid)
                    merged_sums.pop(cid, None)
                    self.transcript_by_cid.pop(cid, None)
                    meta_by_cid.pop(cid, None)
                    continue
                mtime = st.st_mtime
                self.app_transcripts[app][cid] = (chosen, mtime)
                prev = self.transcript_by_cid.get(cid)
                if prev is None or mtime > prev[1]:
                    self.transcript_by_cid[cid] = (chosen, mtime)
                    meta_by_cid[cid] = meta

        if self.transcript_by_cid:
            with _lock:
                for cid, (chosen, _) in self.transcript_by_cid.items():
                    _lru_set(_paths, cid, chosen, _PATHS_CACHE_MAX)

        all_ann_cids = set()
        for app in APP_DIRS:
            all_ann_cids.update(self.app_anns[app].keys())
        for cid in all_ann_cids:
            self._merge_ann_for_cid(cid)

        now = time.time()
        all_candidates = sorted(set(merged_sums) | set(self.transcript_by_cid))
        for cid in all_candidates:
            if cid in self.subagents:
                continue
            raw_sum = merged_sums.get(cid)
            summary = dict(raw_sum) if raw_sum else {}
            if summary:
                _resolve_summary_activity(
                    cid, summary, children_map, transcripts=self.transcript_by_cid, now=now, gemini_home=self.base,
                )
            chosen, mtime = self.transcript_by_cid.get(cid, (None, 0.0))
            meta = meta_by_cid.get(cid)
            if chosen is not None and meta is None:
                meta = _inspect_transcript_meta(chosen)
            view_ts, ann_title, ann_archived = self.ann_by_cid.get(cid, (None, None, False))
            item, is_bg = _build_session_item(
                cid, summary, chosen, mtime, meta, view_ts, ann_title, ann_archived, self.app_failed, now,
            )
            if is_bg:
                self.transcript_subagents.add(cid)
                self.subagents.add(cid)
                continue
            if item is not None:
                self.records[cid] = item
                self._cold_ring[cid] = None
                self._sync_annotation_ring(cid)
                if item.get('running'):
                    self.running_cids.add(cid)

        for ids in self.brain_cids_by_app.values():
            for cid in ids:
                self._sync_cold_ring(cid)
        self.initialized = True
        self._rotate(self._annotation_ring, _COLD_SHARD_SIZE)
        items = sorted(self.records.values(), key=lambda row: (row.get('updated_at') or 0.0, row['native_session_id']))
        return DeltaResult(
            full=True,
            items=items,
            new_subagents=set(self.subagents),
            all_native_ids=self.records.keys(),
        )

    def _delta_scan(self, active_native_ids=(), unread_native_ids=(), *, hydrate_all=False):
        touched = set()
        prev_failed = set(self.app_failed)

        # 1. Check DB + WAL signatures (at most 6 stat() calls).
        for app in APP_DIRS:
            cur_sig = db_and_wal_signature(self.base / app / 'conversation_summaries.db')
            prev_sig = self.app_db_stamps.get(app)
            if cur_sig == prev_sig and app not in self.app_failed:
                continue
            self.app_db_stamps[app] = cur_sig
            same_file = prev_sig and prev_sig[0] and cur_sig[0] and prev_sig[0][:2] == cur_sig[0][:2]
            previous = self.app_cursors.get(app) if same_file and app not in self.app_failed else None
            touched.update(self._refresh_summary_app(app, previous))

        changed_db_cids, new_subagents, promoted = self._refresh_merged_summaries(touched) if touched else (set(), set(), set())
        flipped_failed = prev_failed ^ self.app_failed
        if flipped_failed:
            for cid, rec in self.records.items():
                if cid not in self._merged_summaries and (rec.get('app_dir') in flipped_failed or rec.get('status_unknown')):
                    changed_db_cids.add(cid)
        for cursor in self.app_cursors.values():
            if cursor is not None:
                for cid in cursor.running_or_not_idle_ids:
                    if cid in self.subagents:
                        self._add_ancestors(cid, changed_db_cids)

        # 2. Check brain & annotations dir mtimes (6 stat() calls)
        dir_delta_cids = set()
        ann_dir_scanned_apps = set()
        for app in APP_DIRS:
            ann_dir = self.base / app / 'annotations'
            cur_ann_mtime = _dir_mtime_ns(ann_dir)
            if (cur_ann_mtime != self.ann_dir_stamps.get(app)
                    and time.monotonic() - self._ann_last_full_scan_at.get(app, float("-inf")) >= _ANN_FULL_SCAN_MIN_INTERVAL):
                self._ann_last_full_scan_at[app] = time.monotonic()
                self.ann_dir_stamps[app] = cur_ann_mtime
                ann_dir_scanned_apps.add(app)
                prev_anns = self.app_anns[app]
                new_anns = _scan_single_app_annotations(self.base, app, prev_anns=prev_anns) if cur_ann_mtime is not None else {}
                self.app_anns[app] = new_anns
                for cid in prev_anns.keys() | new_anns.keys():
                    if prev_anns.get(cid) != new_anns.get(cid):
                        dir_delta_cids.add(cid)
                        self._sync_annotation_ring(cid)
                        if cid not in self.records:
                            self._merge_ann_for_cid(cid)

            brain_dir = self.base / app / 'brain'
            cur_brain_mtime = _dir_mtime_ns(brain_dir)
            if cur_brain_mtime != self.brain_dir_stamps.get(app):
                self.brain_dir_stamps[app] = cur_brain_mtime
                prev_brain = self.brain_cids_by_app.get(app, set())
                new_brain = set()
                if cur_brain_mtime is not None:
                    try:
                        with os.scandir(brain_dir) as it:
                            for entry in it:
                                if UUID_RE.fullmatch(entry.name):
                                    new_brain.add(entry.name)
                    except OSError:
                        pass
                added_brain = new_brain - prev_brain
                removed_brain = prev_brain - new_brain
                dir_delta_cids.update(added_brain)
                dir_delta_cids.update(removed_brain)
                for rcid in removed_brain:
                    self.app_transcripts.get(app, {}).pop(rcid, None)
                self.brain_cids_by_app[app] = new_brain
                for cid in added_brain | removed_brain:
                    self._sync_cold_ring(cid)

        # 3. Check active/changed transcripts and a fixed cold shard for no-Hook activity.
        drained_dirty = set(self.dirty_cids)
        self.dirty_cids.clear()
        active_set = {x.strip().lower() for x in active_native_ids if isinstance(x, str) and x.strip()}
        prev_running = set(self.running_cids)
        hot = drained_dirty | changed_db_cids | dir_delta_cids | active_set | prev_running
        for cid in hot & self.subagents:
            self._add_ancestors(cid, hot)
        hot.difference_update(self.subagents)
        candidates = hot.union(self._rotate(self._cold_ring, _COLD_SHARD_SIZE))

        # Rotate known annotation files independently of unread state. Desktop can overwrite
        # a file in place without touching the directory and titles can change on read sessions too.
        # Legacy callers may offer a small priority batch, leaving room for the persistent ring.
        hints = {cid.strip().lower() for cid in islice(unread_native_ids, _UNREAD_ANN_SHARD_SIZE // 2)
                 if isinstance(cid, str) and UUID_RE.fullmatch(cid.strip().lower())}
        annotation_shard = self._rotate(self._annotation_ring, _UNREAD_ANN_SHARD_SIZE - len(hints))
        annotation_candidates = (hints | set(annotation_shard)) - self.subagents - hot
        delta_items = []
        for cid in annotation_candidates:
            if not self._refresh_annotation(cid, ann_dir_scanned_apps, known_only=cid not in hints):
                continue
            view_ts, title, archived = self._merge_ann_for_cid(cid)
            if cid in candidates:
                continue
            old = self.records.get(cid)
            if old is None:
                continue
            if is_ignored_background_session(title=title):
                candidates.add(cid)
                continue
            item = dict(old, last_view_at=view_ts, annotation_title=title, archived=archived,
                        title=old['summary_title'] or old['transcript_title'] or title or 'Antigravity 任务')
            if item != old:
                self.records[cid] = item
                delta_items.append(item)

        now = time.time()
        path_updates = {}
        for cid in candidates:
            if cid in hot:
                self._refresh_annotation(cid, ann_dir_scanned_apps)
            view_ts, ann_title, ann_archived = self._merge_ann_for_cid(cid)

            # Re-stat transcripts in apps that hold brain/<cid>
            best_chosen = None
            best_mtime = 0.0
            best_meta = None
            became_subagent = False
            for app in APP_DIRS:
                in_app_brain = cid in self.brain_cids_by_app.get(app, ())
                if not in_app_brain:
                    if cid not in drained_dirty:
                        continue
                    # dirty_cid fallback: only if brain_dir exists for app
                    if self.brain_dir_stamps.get(app) is None:
                        continue
                logs = self.base / app / 'brain' / cid / '.system_generated' / 'logs'
                chosen, st_tr = _preferred_transcript_with_stat(logs)
                if chosen is None:
                    self.app_transcripts.get(app, {}).pop(cid, None)
                    continue
                if not in_app_brain:
                    self.brain_cids_by_app.setdefault(app, set()).add(cid)
                meta = _inspect_transcript_meta(chosen, st_tr)
                if meta['is_subagent']:
                    became_subagent = True
                    self.app_transcripts.get(app, {}).pop(cid, None)
                    break
                mtime = st_tr.st_mtime
                self.app_transcripts.setdefault(app, {})[cid] = (chosen, mtime)
                if best_chosen is None or mtime > best_mtime:
                    best_chosen = chosen
                    best_mtime = mtime
                    best_meta = meta

            if became_subagent:
                self.transcript_subagents.add(cid)
                self.subagents.add(cid)
                new_subagents.add(cid)
                self._remove_record(cid)
                continue

            if best_chosen is not None:
                prev_tr = self.transcript_by_cid.get(cid)
                self.transcript_by_cid[cid] = (best_chosen, best_mtime)
                if prev_tr is None or prev_tr[0] != best_chosen:
                    path_updates[cid] = best_chosen
            else:
                self.transcript_by_cid.pop(cid, None)

            raw_sum = self._merged_summaries.get(cid)
            summary = dict(raw_sum) if raw_sum else {}
            if summary:
                _resolve_summary_activity(
                    cid, summary, self._children_map, transcripts=self.transcript_by_cid, now=now, gemini_home=self.base,
                )
            item, is_bg = _build_session_item(
                cid, summary, best_chosen, best_mtime, best_meta, view_ts, ann_title, ann_archived, self.app_failed, now,
            )
            if is_bg:
                self.transcript_subagents.add(cid)
                self.subagents.add(cid)
                new_subagents.add(cid)
                self._remove_record(cid)
                continue
            if item is None:
                self._remove_record(cid)
                continue

            prev_record = self.records.get(cid)
            self.records[cid] = item
            if prev_record is None:
                self._cold_ring[cid] = None
                self._sync_annotation_ring(cid)
            if item.get('running'):
                self.running_cids.add(cid)
            else:
                self.running_cids.discard(cid)
            if item != prev_record or cid in active_set or cid in prev_running:
                delta_items.append(item)

        if path_updates:
            with _lock:
                for cid, chosen in path_updates.items():
                    _lru_set(_paths, cid, chosen, _PATHS_CACHE_MAX)

        if hydrate_all:
            items = sorted(self.records.values(), key=lambda row: (row.get('updated_at') or 0.0, row['native_session_id']))
            return DeltaResult(
                full=True,
                items=items,
                new_subagents=set(self.subagents),
                all_native_ids=self.records.keys(),
                promoted_subagents=promoted - self.subagents,
            )
        delta_items.sort(key=lambda row: (row.get('updated_at') or 0.0, row['native_session_id']))
        return DeltaResult(
            full=False,
            items=delta_items,
            new_subagents=new_subagents,
            all_native_ids=self.records.keys(),
            promoted_subagents=promoted - self.subagents,
        )

    def scan_delta(self, *, active_native_ids=(), unread_native_ids=(), force_full=False, hydrate_all=False):
        with self._lock:
            if not self.initialized or force_full:
                return self._cold_scan()
            return self._delta_scan(
                active_native_ids=active_native_ids,
                unread_native_ids=unread_native_ids,
                hydrate_all=hydrate_all,
            )


def _get_discovery_index(gemini_home=None, *, create=True):
    key, base = _resolve_gemini_home_key(gemini_home)
    with _discovery_indices_lock:
        idx = _discovery_indices.get(key)
        if idx is not None:
            _discovery_indices.move_to_end(key)
            return idx
        if not create:
            return None
        idx = AntigravityDiscoveryIndex(base)
        _discovery_indices[key] = idx
        _discovery_indices.move_to_end(key)
        while len(_discovery_indices) > _DISCOVERY_INDICES_MAX:
            _discovery_indices.popitem(last=False)
        return idx


def mark_native_dirty(native_id, gemini_home=None):
    """Mark a native conversation UUID dirty in O(1) so the next delta tick re-stats it."""
    if not isinstance(native_id, str):
        return
    cid = native_id.strip().lower()
    if not UUID_RE.fullmatch(cid):
        return
    if gemini_home is not None:
        idx = _get_discovery_index(gemini_home, create=False)
        if idx is not None:
            with idx._lock:
                idx.dirty_cids.add(cid)
        return
    with _discovery_indices_lock:
        indices = list(_discovery_indices.values())
    for idx in indices:
        with idx._lock:
            idx.dirty_cids.add(cid)


def discover_sessions_delta(
    gemini_home=None,
    *,
    active_native_ids=(),
    unread_native_ids=(),
    force_full=False,
    hydrate_all=False,
):
    """Discover Antigravity conversations incrementally in O(Δ) per steady-state tick."""
    idx = _get_discovery_index(gemini_home, create=True)
    return idx.scan_delta(
        active_native_ids=active_native_ids,
        unread_native_ids=unread_native_ids,
        force_full=force_full,
        hydrate_all=hydrate_all,
    )


def is_subagent_transcript(path):
    """Subagent conversations do not start with an explicit user or board prompt."""
    chosen = preferred_transcript(path)
    if chosen is None:
        return False
    key = str(chosen)
    stamp = _path_stamp(chosen)
    if stamp is not None:
        with _lock:
            hit, meta_entry = _lru_get(_transcript_meta_by_path, key)
            if hit and meta_entry[0] == stamp:
                return meta_entry[1]['is_subagent']
            hit, cached = _lru_get(_subagent_transcript_cache, key)
            if hit and cached[0] == stamp:
                return cached[1]
    result = False
    try:
        with chosen.open('rb') as stream:
            raw = stream.readline(256 * 1024)
        if raw and raw.endswith(b'\n'):
            record = json.loads(raw)
            if (
                isinstance(record, dict)
                and record.get('step_index') == 0
                and record.get('source') != 'USER_EXPLICIT'
                and not _record_has_board_initiation(record)
            ):
                result = not is_board_initiated_transcript(chosen)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if stamp is not None:
        with _lock:
            _lru_set(_subagent_transcript_cache, key, (stamp, result), _FILE_META_CACHE_MAX)
    return result


def _extract_step_usage(record):
    """Extract normalized token counters from one MODEL PLANNER_RESPONSE record, or None."""
    if not isinstance(record, dict):
        return None
    inp = record.get('input_tokens')
    cr = record.get('cache_read_tokens')
    out = record.get('output_tokens')
    has_any = False
    vals = {}
    for name, raw in (('input_tokens', inp), ('cache_read_tokens', cr), ('output_tokens', out)):
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
            vals[name] = raw
            has_any = True
        else:
            vals[name] = 0
    if not has_any:
        return None
    vals['cache_write_tokens'] = 0
    vals['total_tokens'] = vals['input_tokens'] + vals['cache_read_tokens'] + vals['output_tokens']
    return vals


CONTEXT_SESSION_FIELDS = ('context_tokens', 'context_limit', 'compaction_count', 'last_compaction_at')


def _context_token_count(record):
    values = [record.get(key) for key in ('input_tokens', 'cache_read_tokens')]
    counts = [value for value in values if type(value) is int and value >= 0]
    return sum(counts) if counts else None


def _observe_context(record, context, pending):
    """Pair each checkpoint with the next model step, even across incremental reads."""
    if record.get('type') == 'CHECKPOINT':
        step = record.get('step_index')
        timestamp = record.get('created_at') or record.get('timestamp')
        before = _context_token_count(record)
        checkpoint = {
            'step_index': step if type(step) is int and step >= 0 else None,
            'timestamp': timestamp,
            'before_tokens': before if before is not None else context,
            'after_tokens': None,
        }
        pending.append(checkpoint)
        return context, checkpoint
    if record.get('type') == 'PLANNER_RESPONSE' and record.get('source') == 'MODEL':
        context = _context_token_count(record)
        for checkpoint in pending:
            checkpoint['after_tokens'] = context
        pending.clear()
    return context, None


@lru_cache(maxsize=8192)
def _cached_context_and_compactions(path, stamp):
    recent = deque(maxlen=5)
    pending = deque(maxlen=5)
    context = None
    count = 0
    checkpoint_at_tail = False
    last_non_checkpoint_at = None
    with path.open('rb') as stream:
        for raw in stream:
            if not raw.endswith(b'\n'):
                break
            try:
                record = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(record, dict):
                context, checkpoint = _observe_context(record, context, pending)
                checkpoint_at_tail = checkpoint is not None
                if checkpoint is not None:
                    recent.append(checkpoint)
                    count += 1
                else:
                    last_non_checkpoint_at = record.get('created_at') or record.get('timestamp') or last_non_checkpoint_at
    latest = recent[-1] if recent else {}
    return {
        'context_tokens': context or 0,
        'context_limit': 512000,
        'compaction_count': count,
        'last_compaction_step': latest.get('step_index'),
        'last_compaction_at': latest.get('timestamp'),
        'compactions': list(recent),
        'checkpoint_at_tail': checkpoint_at_tail,
        'last_non_checkpoint_at': _parse_timestamp(last_non_checkpoint_at),
    }


def context_and_compaction_info(path):
    chosen = preferred_transcript(path)
    try:
        if chosen is not None:
            info = chosen.stat()
            stamp = (info.st_ino, info.st_mtime_ns, info.st_size)
            with _lock:
                hit, meta_entry = _lru_get(_transcript_meta_by_path, str(chosen))
                if hit and meta_entry[0] == stamp:
                    return copy.deepcopy(meta_entry[1]['context'])
            return copy.deepcopy(_cached_context_and_compactions(
                chosen, (info.st_ino, info.st_size, info.st_mtime_ns),
            ))
    except OSError:
        pass
    return {
        'context_tokens': 0, 'context_limit': 512000, 'compaction_count': 0,
        'last_compaction_step': None, 'last_compaction_at': None, 'compactions': [],
    }


def turn_metrics_summary(path):
    """Detailed latest-turn metrics: tokens, breakdown, duration_ms, and turn_started_at."""
    chosen = preferred_transcript(path)
    if chosen is None:
        return {}
    key = _cached_realpath(str(chosen))
    stamp = _path_stamp(chosen)
    if stamp is not None:
        with _lock:
            hit, meta_entry = _lru_get(_transcript_meta_by_path, key)
            if hit and meta_entry[0] == stamp:
                return copy.deepcopy(meta_entry[1]['stats'])
            hit, cached = _lru_get(_turn_metrics_cache, key)
            if hit and cached[0] == stamp:
                return copy.deepcopy(cached[1])
    try:
        with chosen.open('rb') as stream:
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - 4 * 1024 * 1024))
            data = stream.read()
    except OSError:
        return {}
    lines = data.splitlines()
    if size > 4 * 1024 * 1024 and lines:
        lines = lines[1:]
    by_step = {}
    turn_start_ts = None
    last_step_ts = None
    for raw in lines:
        try:
            record = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict):
            continue
        if _is_auto_nudge_content(record.get('content')):
            continue
        is_user_boundary = (
            (record.get('type') == 'USER_INPUT' and record.get('source') == 'USER_EXPLICIT')
            or _record_board_followup(record)[0] is not None
        )
        if not is_user_boundary and record.get('type') == 'GENERIC':
            if _parse_board_question_answer(record.get('content'), record=record) or _parse_desktop_question_answer(record, None):
                is_user_boundary = True
        if is_user_boundary:
            by_step = {}
            turn_start_ts = _parse_timestamp(record.get('created_at'))
            last_step_ts = None
            continue
        if record.get('type') == 'PLANNER_RESPONSE' and record.get('source') == 'MODEL':
            step_ts = _parse_timestamp(record.get('created_at'))
            if step_ts is not None:
                if last_step_ts is None or step_ts >= last_step_ts:
                    last_step_ts = step_ts
            idx = record.get('step_index')
            usage = _extract_step_usage(record)
            if isinstance(idx, int) and usage is not None:
                by_step[idx] = usage
    result = _finalize_turn_metrics(by_step, turn_start_ts, last_step_ts)
    if stamp is not None:
        with _lock:
            _lru_set(_turn_metrics_cache, key, (stamp, copy.deepcopy(result)), _FILE_META_CACHE_MAX)
    return result


def turn_stats(path):
    """Token use of the latest turn (since the last human or board user prompt)."""
    summary = turn_metrics_summary(path)
    return {'last_turn_tokens': summary['last_turn_tokens']} if 'last_turn_tokens' in summary else {}


def _read_tail_records(chosen, tail_bytes=64 * 1024):
    """Read complete JSONL dict records from the tail of `chosen` (oldest-to-newest)."""
    try:
        with chosen.open('rb') as stream:
            stream.seek(0, 2)
            size = stream.tell()
            if size == 0:
                return [], 0, size
            offset = max(0, size - tail_bytes)
            stream.seek(offset)
            data = stream.read()
    except OSError:
        return [], 0, 0
    last_nl = data.rfind(b'\n')
    if last_nl >= 0:
        chunk = data[:last_nl + 1]
    elif offset == 0:
        chunk = data
    else:
        return [], offset, size
    lines = chunk.splitlines()
    if offset > 0 and lines:
        lines = lines[1:]
    records = []
    for raw in lines:
        if not raw.strip():
            continue
        try:
            record = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(record, dict):
            records.append(record)
    return records, offset, size


def active_turn_is_board_driven(path):
    """Return True if the latest turn-initiating step in this transcript came from SessionBoard."""
    chosen = preferred_transcript(path)
    if chosen is None:
        return False
    for window in (64 * 1024, 512 * 1024, 4 * 1024 * 1024):
        records, offset, _size = _read_tail_records(chosen, tail_bytes=window)
        for record in reversed(records):
            step_type = record.get('type')
            content = record.get('content')
            if _is_auto_nudge_content(content):
                continue
            has_board_marker = isinstance(content, str) and (
                '<session-board-request>' in content or BOARD_MARKER in content
            )
            if step_type == 'SYSTEM_MESSAGE':
                if extract_workflow_trigger(content)[0] is not None:
                    return False
                if has_board_marker or _record_board_followup(record)[0] is not None:
                    return True
                continue
            if step_type == 'USER_INPUT':
                if has_board_marker or _record_board_followup(record)[0] is not None:
                    return True
                return False
        if offset == 0:
            break
    return False


def _completed_planner_text(record, *, allow_missing_source=False):
    if record.get('type') != 'PLANNER_RESPONSE' or record.get('tool_calls'):
        return None
    source = record.get('source')
    if source != 'MODEL' and not (source is None and allow_missing_source):
        return None
    if record.get('status') not in (None, 'DONE'):
        return None
    content = record.get('content')
    return content if isinstance(content, str) and content.strip() else None


def latest_final_answer_step(path):
    """Return the last meaningful reply, including any preceding interrupted segments."""
    chosen = preferred_transcript(path)
    if chosen is None:
        return None
    answer = None
    for window in (64 * 1024, 512 * 1024, 4 * 1024 * 1024):
        records, offset, _size = _read_tail_records(chosen, tail_bytes=window)
        meaningful = (record for record in reversed(records) if record.get('type') in _MEANINGFUL_STEP_TYPES)
        last_record = next(meaningful, None)
        if last_record is None:
            if offset == 0:
                break
            continue
        content = _completed_planner_text(last_record, allow_missing_source=True)
        if content is None:
            return None
        step_idx = last_record.get('step_index')
        if not isinstance(step_idx, int) or isinstance(step_idx, bool):
            step_idx = 0
        parts = [content]
        previous = next(meaningful, None)
        while previous is not None and _is_stream_interrupted_continue(previous):
            previous = next(meaningful, None)
            if previous is None:
                break
            content = _completed_planner_text(previous)
            if content is None:
                break
            parts.append(content)
            previous = next(meaningful, None)
        answer = (step_idx, '\n\n'.join(reversed(parts)))
        # A window may end at the retry event or before reaching it.
        if previous is not None or offset == 0:
            break
    return answer



def uncalled_question_promise_step(path):
    reply = latest_final_answer_step(path)
    return reply if reply and promised_uncalled_question_card(reply[1]) else None


def current_turn_was_auto_nudged(path):
    """Return True if the active turn already contains a <session-board-auto-nudge> step."""
    chosen = preferred_transcript(path)
    if chosen is None:
        return False
    for window in (64 * 1024, 512 * 1024, 4 * 1024 * 1024):
        records, offset, _size = _read_tail_records(chosen, tail_bytes=window)
        for record in reversed(records):
            step_type = record.get('type')
            content = record.get('content')
            if _is_auto_nudge_content(content):
                return True
            if step_type == 'SYSTEM_MESSAGE':
                if extract_workflow_trigger(content)[0] is not None:
                    return False
                has_board = isinstance(content, str) and (
                    '<session-board-request>' in content or BOARD_MARKER in content
                )
                if has_board or _record_board_followup(record)[0] is not None:
                    return False
                continue
            if step_type == 'USER_INPUT':
                return False
        if offset == 0:
            break
    return False


def _parse_ask_question_list(raw_questions):
    """Parse ask_question `questions` arg whether stored as list or JSON string."""
    parsed = raw_questions
    for _ in range(2):
        if isinstance(parsed, str):
            parsed = _decode_arg(parsed)
        else:
            break
    if not isinstance(parsed, list):
        return []
    return [
        q for q in parsed
        if isinstance(q, dict) and isinstance(q.get('question'), str) and q['question'].strip()
    ]


_ASK_QUESTION_ANSWER_MARKERS = (
    '\nA1:',
    '用户在会话看板已回答',
    '用户跳过了提问选项卡片',
    'User answered',
)


def _looks_like_ask_question_result(record):
    if not isinstance(record, dict):
        return False
    if record.get('tool_name') == 'ask_question':
        return True
    content = record.get('content')
    if isinstance(content, str):
        if content.startswith('A1:') or any(m in content for m in _ASK_QUESTION_ANSWER_MARKERS):
            return True
    return False


def _find_pending_ask_question_record(records):
    """Find an unanswered PLANNER_RESPONSE ask_question at the tail of transcript records.

    Handles both single-tool ask_question (the last record) and parallel tool calls
    (e.g. update_focus + ask_question) where fast sibling tools already wrote GENERIC
    results while ask_question is still awaiting the user's choice.
    """
    if not records:
        return None
    trailing_generic = 0
    for rec in reversed(records[-8:]):
        if not isinstance(rec, dict):
            return None
        rtype = rec.get('type')
        if rtype == 'PLANNER_RESPONSE':
            if rec.get('source') not in {'MODEL', None} or rec.get('status') == 'ERROR':
                return None
            tool_calls = rec.get('tool_calls')
            if not isinstance(tool_calls, list) or not tool_calls:
                return None
            # If every tool call in this step already produced a result, ask_question is no longer pending.
            if trailing_generic >= len(tool_calls):
                return None
            for call in tool_calls:
                if not isinstance(call, dict) or call.get('name') != 'ask_question':
                    continue
                args = call.get('args')
                if not isinstance(args, dict):
                    continue
                questions = _parse_ask_question_list(args.get('questions'))
                if questions:
                    step_idx = rec.get('step_index')
                    return {
                        'step_index': step_idx if isinstance(step_idx, int) and not isinstance(step_idx, bool) else 0,
                        'questions': questions,
                    }
            return None
        if rtype == 'GENERIC':
            if _looks_like_ask_question_result(rec):
                return None
            trailing_generic += 1
            if trailing_generic > 4:
                return None
            continue
        if rtype in {'HOOK', 'EPHEMERAL_MESSAGE', 'METADATA'}:
            continue
        # USER_INPUT or any other record means the turn moved on.
        return None
    return None


def pending_desktop_question(path):
    """Return {'step_index': ..., 'questions': [...]} if the transcript tail has an unanswered ask_question."""
    chosen = preferred_transcript(path)
    if chosen is None:
        return None
    try:
        resolved = chosen.resolve()
        st = resolved.stat()
    except OSError:
        return None
    cache_key = str(resolved)
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _lock:
        hit, cached = _lru_get(_desktop_question_cache, cache_key)
        if hit and cached[0] == stamp:
            return copy.deepcopy(cached[1]) if cached[1] is not None else None

    tail_records = []
    for window in (64 * 1024, 512 * 1024, 4 * 1024 * 1024):
        records, offset, _size = _read_tail_records(resolved, tail_bytes=window)
        if records:
            tail_records = records
            if any(isinstance(r, dict) and r.get('type') in {'PLANNER_RESPONSE', 'USER_INPUT'} for r in records[-8:]) or offset == 0:
                break
        if offset == 0:
            break

    result = _find_pending_ask_question_record(tail_records)

    with _lock:
        _lru_set(_desktop_question_cache, cache_key, (stamp, copy.deepcopy(result) if result is not None else None), _DESKTOP_QUESTION_CACHE_MAX)
    return result


def latest_answered_desktop_question(path):
    """Pair the latest successful native answer with its planner in the current user turn."""
    from tatai.core import hook_protocol

    chosen = preferred_transcript(path)
    if chosen is None:
        return None
    try:
        resolved = chosen.resolve()
        st = resolved.stat()
    except OSError:
        return None
    cache_key = str(resolved)
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _lock:
        hit, cached = _lru_get(_answered_desktop_question_cache, cache_key)
        if hit and cached[0] == stamp:
            return copy.deepcopy(cached[1])

    result = None
    for window in (64 * 1024, 512 * 1024, 4 * 1024 * 1024):
        records, offset, _size = _read_tail_records(resolved, tail_bytes=window)
        boundary = next((i for i in range(len(records) - 1, -1, -1)
                         if records[i].get('type') == 'USER_INPUT'), None)
        if boundary is None:
            if offset == 0:
                break
            continue
        for i in range(len(records) - 1, boundary, -1):
            record = records[i]
            content = record.get('content')
            if (record.get('type') != 'GENERIC' or record.get('status') != 'DONE'
                    or record.get('error') or not isinstance(content, str)
                    or not re.search(r'(?m)^\s*A[1-9]\d*[:：]', content)
                    or re.search(r'(?im)^\s*ERROR\b', content)):
                continue
            planner = next((r for r in reversed(records[boundary + 1:i])
                            if r.get('type') == 'PLANNER_RESPONSE'), None)
            if not planner or planner.get('status') == 'ERROR' or planner.get('error'):
                continue
            for call in planner.get('tool_calls') or []:
                if not isinstance(call, dict) or call.get('name') != 'ask_question':
                    continue
                args = call.get('args')
                questions = _parse_ask_question_list(args.get('questions')) if isinstance(args, dict) else []
                parsed = hook_protocol.parse_antigravity_question_response(content, questions)
                if parsed and type(record.get('step_index')) is int and type(planner.get('step_index')) is int:
                    result = {'step_index': record['step_index'], 'planner_step_index': planner['step_index'],
                              'questions': parsed[0], 'answers': parsed[1]}
                    break
            if result is not None:
                break
        break
    with _lock:
        _lru_set(_answered_desktop_question_cache, cache_key, (stamp, copy.deepcopy(result)),
                 _DESKTOP_QUESTION_CACHE_MAX)
    return result


_board_turn_cache = OrderedDict()
_BOARD_TURN_CACHE_MAX = 4096


@lru_cache(maxsize=4096)
def _board_initiated_transcript(path, stamp):
    try:
        with open(path, 'rb') as stream:
            for _ in range(10):
                line = stream.readline()
                if not line:
                    break
                try:
                    record = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if _record_has_board_initiation(record):
                    return True
                if (isinstance(record, dict) and record.get('type') == 'USER_INPUT'
                        and record.get('source') in ('USER_EXPLICIT', None)):
                    return False
    except OSError:
        return False
    return False


def is_board_initiated_transcript(path):
    """Recover board ownership using the first ten records of the conversation."""
    try:
        chosen = preferred_transcript(path)
        if chosen is None:
            return False
        st = chosen.stat()
    except OSError:
        return False
    return _board_initiated_transcript(chosen, (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))


def last_turn_is_board_followup(path):
    """Return True if the latest user turn in `path` came from a board follow-up (USER_INPUT or App-bridge SYSTEM_MESSAGE)."""
    chosen = preferred_transcript(path)
    if chosen is None:
        return False
    try:
        resolved = chosen.resolve()
        st = resolved.stat()
    except OSError:
        return False
    cache_key = str(resolved)
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _lock:
        hit, cached = _lru_get(_board_turn_cache, cache_key)
        if hit and cached[0] == stamp:
            return cached[1]
    found = False
    for window in (64 * 1024, 512 * 1024, 4 * 1024 * 1024):
        records, offset, _size = _read_tail_records(resolved, tail_bytes=window)
        matched_user = False
        for rec in reversed(records):
            if not isinstance(rec, dict):
                continue
            rtype = rec.get('type')
            if rtype == 'USER_INPUT':
                matched_user = True
                raw_text = rec.get('content')
                if isinstance(raw_text, str):
                    bfollow, req_id = extract_board_followup(raw_text)
                    found = (bfollow is not None) or bool(req_id)
                break
            if rtype == 'SYSTEM_MESSAGE':
                raw_text = rec.get('content')
                if extract_workflow_trigger(raw_text)[0] is not None:
                    matched_user = True
                    break
                if isinstance(raw_text, str):
                    bfollow, req_id = extract_board_followup(raw_text)
                    if (bfollow is not None) or bool(req_id):
                        matched_user = True
                        found = True
                        break
        if matched_user or offset == 0:
            break
    with _lock:
        _lru_set(_board_turn_cache, cache_key, (stamp, found), _BOARD_TURN_CACHE_MAX)
    return found


def known_projects(config_dir=None):
    """Folders configured as Antigravity projects in ~/.gemini/config/projects/*.json."""
    directory = Path(config_dir) if config_dir else PROJECTS_CONFIG_DIR
    skip_temp = config_dir is None
    result, seen = [], set()
    try:
        files = sorted(directory.glob('*.json'))
    except OSError:
        return []
    home = os.path.realpath(str(Path.home()))
    for path in files:
        try:
            if path.stat().st_size > 512 * 1024:
                continue
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(data, dict) or data.get('sidecar'):
            continue
        resources = ((data.get('projectResources') or {}).get('resources'))
        for res in resources if isinstance(resources, list) else []:
            if not isinstance(res, dict):
                continue
            uri = res.get('folderUri') if isinstance(res.get('folderUri'), str) else None
            if not uri:
                for kind in ('gitFolder', 'localFolder', 'folder'):
                    block = res.get(kind)
                    if isinstance(block, dict) and isinstance(block.get('folderUri'), str):
                        uri = block['folderUri']
                        break
            if not uri:
                continue
            folder = unquote(urlsplit(uri).path) if uri.startswith('file://') else uri
            if not os.path.isabs(folder) or not os.path.isdir(folder):
                continue
            real = os.path.realpath(folder)
            if real in seen or real == home or (skip_temp and real.startswith(TEMPORARY_ROOTS)):
                continue
            seen.add(real)
            name = data.get('name').strip()[:120] if isinstance(data.get('name'), str) and data.get('name').strip() else Path(real).name
            result.append({
                'projectId': real,
                'name': name,
                'rootPath': real,
                'isGitRepository': os.path.exists(os.path.join(real, '.git')),
            })
    return sorted(result, key=lambda item: item['name'].lower())


_ORIG_DISCOVER_SESSIONS = discover_sessions
_ORIG_SCAN_SUMMARIES = _scan_desktop_summaries_with_health
