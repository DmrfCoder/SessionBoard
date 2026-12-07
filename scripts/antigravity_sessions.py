"""Read Google Antigravity transcripts and workspace project metadata (read only).

Transcripts live in ~/.gemini/<antigravity|antigravity-ide|antigravity-cli>/brain/<uuid>/.system_generated/logs/
as `transcript.jsonl` and `transcript_full.jsonl` (untruncated). The board only
reads them; it never writes into host brain directories.
"""
import copy
from collections import deque
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from functools import lru_cache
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
from antigravity_hook_dispatch import APP_DIRS, USER_REQUEST_RE, allowed_brain_roots, annotation_info, clean_user_input
from observed_sessions import clean_model_name, is_ignored_background_session

GEMINI_HOME = Path.home() / '.gemini'
PROJECTS_CONFIG_DIR = GEMINI_HOME / 'config' / 'projects'
UUID_RE = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')
BOARD_REQUEST_RE = re.compile(r'\n<session-board-request>([A-Za-z0-9_-]{8,100})</session-board-request>\n')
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
WORKFLOW_TRIGGER_RE = re.compile(
    r'<larkai-antigravity-native(?P<attrs>\s[^>]*)?>\s*(?P<body>.*?)</larkai-antigravity-native>',
    re.DOTALL,
)
WORKFLOW_REQUEST_ID_RE = re.compile(r'''\srequest(?:[-_]id)?\s*=\s*(["'])([^"']+)\1''')
MESSAGE_HEADER_RE = re.compile(r'^\[Message\][^\n]*?\bcontent=')
WORKSPACE_PREFIX_RE = re.compile(r'^请在工作目录\s+\S[^\n]*?\s+下处理以下任务：\s*')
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
_BG_TASK_TAIL_BYTES = 512 * 1024
_BG_TASK_MAX_AGE_SECONDS = 7200

_paths = {}
_annotation_cache = {}
_unarchived_bg_ids = set()
_desktop_question_cache = {}
_DESKTOP_QUESTION_CACHE_MAX = 512
_background_task_cache = {}
_BACKGROUND_TASK_CACHE_MAX = 512
_subagent_step_cache = {}
_SUBAGENT_STEP_CACHE_MAX = 128
_SUBAGENT_STEP_TAIL_BYTES = 48 * 1024
_subagent_parent_cache = {}
_SUBAGENT_PARENT_CACHE_TTL = 10.0
_SUBAGENT_PARENT_CACHE_MAX = 512
_lock = threading.Lock()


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
        cached = _paths.get(native_id)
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
                _paths[native_id] = chosen
            return chosen
    return None


def known_transcript(native_id, hint=None):
    """Fast path for list refreshes without scanning directories unless cached/hinted."""
    if not isinstance(native_id, str) or not UUID_RE.fullmatch(native_id):
        return None
    with _lock:
        cached = _paths.get(native_id)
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


def _clean_board_title(text):
    """Strip board relay/workspace wrappers so board-created sessions get a clean title."""
    if not isinstance(text, str):
        return None
    body = WORKSPACE_PREFIX_RE.sub('', text.strip())
    opening = '<待确认的用户需求>\n'
    closing = '\n</待确认的用户需求>'
    if body.startswith('请先理解并复述下面的用户需求') and opening in body and body.endswith(closing):
        body = body.split(opening, 1)[1][:-len(closing)].strip()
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
        err = record.get('error')
        if isinstance(err, str) and err.strip():
            compact = ' '.join(err.strip().split())[:280]
            return {'role': 'assistant', 'text': f'系统重试/异常：{compact}', 'timestamp': timestamp,
                    'images': [], 'board': False, 'tool_only': True}
    return None


def _mark_prev_assistant_turn_end(messages, state):
    """Mark `turn_end = True` on the most recent non-tool-only assistant item before a scheduled wakeup."""
    prev_items = state.get('items') if isinstance(state, dict) and isinstance(state.get('items'), list) else ()
    for bucket in (messages, prev_items):
        for prev in reversed(bucket):
            role = prev.get('role')
            if role == 'user':
                return
            if role == 'assistant' and not prev.get('tool_only'):
                prev['turn_end'] = True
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
            last_step_ts = 0.0
            last_reply_tool_less = False
            pending_calls = []
            generic_idx = 0
            if isinstance(state, dict):
                state['pending_questions'] = None
                state['daemon_task_ids'] = set()
                state['last_step_ts'] = 0.0
                state['last_reply_tool_less'] = False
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
        if isinstance(record, dict) and _is_scheduled_turn_wakeup(
            record, daemon_task_ids, last_step_ts, last_reply_tool_less,
        ):
            _mark_prev_assistant_turn_end(messages, state)
            last_reply_tool_less = False
            pending_questions = None
        item = parse_line(record, pending_questions=pending_questions)
        if isinstance(record, dict):
            step_type = record.get('type')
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
            elif step_type == 'SYSTEM_MESSAGE' and item is not None and item.get('role') == 'user':
                pending_questions = None
                last_reply_tool_less = False
            elif step_type == 'GENERIC':
                matched_call = pending_calls[generic_idx] if generic_idx < len(pending_calls) else None
                generic_idx += 1
                if item is not None and item.get('role') == 'user':
                    pending_questions = None
                    last_reply_tool_less = False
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
            item['line'] = (start, len(raw))
            messages.append(item)
    if isinstance(state, dict):
        state['pending_questions'] = pending_questions
        state['daemon_task_ids'] = daemon_task_ids
        state['last_step_ts'] = last_step_ts
        state['last_reply_tool_less'] = last_reply_tool_less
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
    question card, ending a turn before a scheduled wakeup, before the next user
    message, or at turn completion are marked `final_answer`.
    """
    result = []
    for index, original in enumerate(messages):
        item = dict(original)
        tool_only = bool(item.pop('tool_only', False))
        asks_question = bool(item.pop('asks_question', False))
        turn_end = bool(item.pop('turn_end', False))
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
                        return title
                if record.get('type') == 'USER_INPUT' and record.get('source') == 'USER_EXPLICIT':
                    text = clean_user_input(record.get('content'))
                    if text:
                        return text.splitlines()[0][:120]
    except OSError:
        return None
    return None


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
                    stamp = _parse_timestamp(record.get('created_at'))
                    if stamp is not None:
                        return stamp
    except OSError:
        return None
    return None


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


def _is_scheduled_turn_wakeup(record, daemon_task_ids, last_step_ts, last_reply_tool_less):
    """Return True if `record` is a scheduled/cron SYSTEM_MESSAGE initiating a new turn."""
    sender_tid, _body = _extract_scheduled_task_message(record)
    if not sender_tid:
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


def _parse_active_background_tasks(resolved, *, is_subagent=False):
    """Extract unfinished non-daemon tasks and their log paths from the transcript tail."""
    records, _offset, _size = _read_tail_records(resolved, tail_bytes=_BG_TASK_TAIL_BYTES)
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
    cache_key = (str(resolved), st.st_size, st.st_mtime_ns, bool(is_subagent))
    with _lock:
        cached = _background_task_cache.get(cache_key)
    if cached is None:
        parsed = _parse_active_background_tasks(resolved, is_subagent=bool(is_subagent))
        with _lock:
            if len(_background_task_cache) >= _BACKGROUND_TASK_CACHE_MAX:
                _background_task_cache.clear()
            _background_task_cache[cache_key] = dict(parsed)
        active = parsed
    else:
        active = cached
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


def has_active_background_task(path, *, now=None, is_subagent=False):
    """Return True if the transcript has an unfinished non-daemon background task."""
    return bool(active_background_tasks(path, now=now, is_subagent=is_subagent))


def _scan_desktop_summaries_with_health(gemini_home=None):
    """Read Antigravity's conversation_summaries.db across app data dirs (read only).

    Returns `(summaries_by_id, subagent_ids, children_map, failed_apps, present_apps)`.
    Subagents (nested, named agents, child conversations, or killed/non-user
    cascades) are collected in `subagent_ids` and never included in `summaries_by_id`.
    Non-killed child rows are indexed in `children_map` by `parent_conversation_id`.
    """
    base = Path(gemini_home) if gemini_home else GEMINI_HOME
    summaries, subagents = {}, set()
    parent_by_child = {}
    child_rows = {}
    failed_apps = set()
    present_apps = set()
    for app in APP_DIRS:
        db_path = base / app / 'conversation_summaries.db'
        try:
            info = db_path.lstat()
            if not stat.S_ISREG(info.st_mode):
                continue
        except OSError:
            continue
        present_apps.add(app)
        conn = _open_readonly_sqlite(db_path, timeout=1.5, allow_immutable_fallback=False)
        if conn is None:
            failed_apps.add(app)
            continue
        try:
            try:
                for row in conn.execute('SELECT conversation_id, parent_id FROM conversation_parents'):
                    cid, parent_id = row[0], row[1]
                    if isinstance(cid, str) and UUID_RE.fullmatch(cid):
                        subagents.add(cid)
                        summaries.pop(cid, None)
                        if isinstance(parent_id, str) and UUID_RE.fullmatch(parent_id) and parent_id != cid:
                            parent_by_child[cid] = parent_id
            except sqlite3.Error:
                try:
                    for row in conn.execute('SELECT conversation_id FROM conversation_parents'):
                        cid = row[0]
                        if isinstance(cid, str) and UUID_RE.fullmatch(cid):
                            subagents.add(cid)
                            summaries.pop(cid, None)
                except sqlite3.Error:
                    pass
            rows = conn.execute('SELECT * FROM conversation_summaries').fetchall()
        except sqlite3.Error:
            failed_apps.add(app)
            continue
        finally:
            conn.close()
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
                         else parent_by_child.get(cid))
            is_subagent = (
                cid in subagents
                or bool(raw_parent)
                or (isinstance(data.get('nesting_depth'), int) and data['nesting_depth'] > 0)
                or bool(data.get('agent_name'))
            )
            if is_subagent:
                if parent_id:
                    prev_child = child_rows.get(cid)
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
                        child_rows[cid] = {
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
                subagents.add(cid)
                summaries.pop(cid, None)
                continue
            if killed:
                continue
            previous = summaries.get(cid)
            if previous and previous.get('updated_at', 0.0) > updated_at:
                continue
            raw_title = data.get('title')
            title = raw_title.strip()[:500] if isinstance(raw_title, str) and raw_title.strip() else None
            summaries[cid] = {
                'native_session_id': cid,
                'summary_title': title,
                'cwd': _workspace_cwd(data.get('workspace_uris')) or (previous or {}).get('cwd'),
                'updated_at': updated_at,
                'prompt_at': _parse_timestamp(data.get('last_user_input_time')),
                'status': status,
                'not_fully_idle': not_idle,
                'running': status == 'CASCADE_RUN_STATUS_RUNNING' or not_idle,
                'idle': status == 'CASCADE_RUN_STATUS_IDLE' and not not_idle,
                'app_dir': app,
            }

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
        queue = list(children_map.get(cid) or [])
        while queue:
            child = queue.pop(0)
            child_cid = child.get('cid')
            if not child_cid or child_cid in visited:
                continue
            visited.add(child_cid)
            descendants.append(child)
            if child_cid in children_map:
                queue.extend(children_map[child_cid])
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
    cache_key = (str(resolved), st.st_mtime_ns, st.st_size)
    with _lock:
        cached = _subagent_step_cache.get(cache_key)
    if cached is not None:
        return cached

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
        if len(_subagent_step_cache) >= _SUBAGENT_STEP_CACHE_MAX:
            _subagent_step_cache.clear()
        _subagent_step_cache[cache_key] = result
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
                row = conn.execute('SELECT * FROM conversation_summaries WHERE conversation_id=?',
                                   (native_id,)).fetchone()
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
        cached = _subagent_parent_cache.get(key)
        if cached is not None and cached[0] == fingerprint and cached[1] > now:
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
        if len(_subagent_parent_cache) >= _SUBAGENT_PARENT_CACHE_MAX:
            _subagent_parent_cache.clear()
        _subagent_parent_cache[key] = (fingerprint, now + _SUBAGENT_PARENT_CACHE_TTL, result)
    return result


def _has_active_background_work(cid, children_map, transcripts=None, now=None, *, gemini_home=None, root_transcript=None):
    """Return True if `cid` has a running descendant or unfinished non-daemon background task."""
    descendants = _collect_descendants(cid, children_map)

    for child in descendants:
        if child.get('status') == 'CASCADE_RUN_STATUS_RUNNING':
            return True

    root_path = preferred_transcript(root_transcript) if root_transcript else None
    if root_path is None and transcripts and cid in transcripts:
        entry = transcripts[cid]
        cand = entry[0] if isinstance(entry, tuple) else entry
        root_path = preferred_transcript(cand)
    if root_path is None and cid:
        root_path = find_transcript(cid, gemini_home=gemini_home)
    if root_path is not None and has_active_background_task(root_path, now=now):
        return True

    for child in descendants:
        if not child.get('not_fully_idle'):
            continue
        desc_path = _descendant_transcript(child['cid'], child.get('app'), gemini_home=gemini_home)
        if desc_path is not None and has_active_background_task(desc_path, now=now, is_subagent=True):
            return True

    return False


def inspect_transcript_tail(path):
    """Inspect the last valid JSONL dict record within the last 64KB of `path`."""
    result = {
        'exists': False,
        'tail_is_final_answer': False,
        'last_final_answer_at': 0.0,
        'tail_awaiting_reply': False,
        'tail_step_at': 0.0,
    }
    chosen = preferred_transcript(path) if path is not None else None
    if chosen is None:
        return result
    try:
        size = chosen.stat().st_size
        result['exists'] = True
        if size <= 0:
            return result
        read_len = min(size, 65536)
        with chosen.open('rb') as stream:
            if size > read_len:
                stream.seek(size - read_len)
            chunk = stream.read(read_len)
    except OSError:
        return result
    lines = chunk.decode('utf-8', errors='replace').splitlines()
    for raw_line in reversed(lines):
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            return result
        if not isinstance(rec, dict):
            return result
        step_at = _parse_timestamp(rec.get('created_at')) or 0.0
        result['tail_step_at'] = step_at
        rec_type = rec.get('type')
        rec_source = rec.get('source')
        content = rec.get('content')
        is_final = (
            rec_type == 'PLANNER_RESPONSE'
            and rec.get('status') == 'DONE'
            and not rec.get('tool_calls')
            and isinstance(content, str)
            and bool(content.strip())
        )
        result['tail_is_final_answer'] = is_final
        result['last_final_answer_at'] = step_at if is_final else 0.0
        result['tail_awaiting_reply'] = (
            rec_type == 'USER_INPUT'
            or (rec_type == 'SYSTEM_MESSAGE' and rec_source in {'SYSTEM', 'USER', 'USER_EXPLICIT', 'SYSTEM_SDK'})
        )
        return result
    return result


def _transcript_tail_is_final_answer(path):
    """Return True iff the last valid JSONL record in `path` (within last 64KB) is a completed final PLANNER_RESPONSE."""
    return inspect_transcript_tail(path)['tail_is_final_answer']


def _probe_children_map(conn, root_id, default_app):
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
        rows = conn.execute(
            f'SELECT * FROM conversation_summaries WHERE parent_conversation_id IN ({placeholders})',
            tuple(frontier),
        ).fetchall()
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
            m_placeholders = ','.join('?' for _ in missing)
            pid_by_cid = dict(missing)
            for row in conn.execute(
                f'SELECT * FROM conversation_summaries WHERE conversation_id IN ({m_placeholders})',
                tuple(pid_by_cid),
            ):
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


def probe_conversation_status(native_id, transcript_path=None, gemini_home=None):
    """Probe single-conversation run status without full DB scan or immutable WAL fallback."""
    base = Path(gemini_home) if gemini_home else GEMINI_HOME
    valid_id = isinstance(native_id, str) and bool(UUID_RE.fullmatch(native_id))
    chosen = preferred_transcript(transcript_path) if transcript_path else None
    if chosen is None and valid_id:
        chosen = find_transcript(native_id, gemini_home=base)
    tail_info = inspect_transcript_tail(chosen) if chosen is not None else {
        'exists': False,
        'tail_is_final_answer': False,
        'last_final_answer_at': 0.0,
        'tail_awaiting_reply': False,
        'tail_step_at': 0.0,
    }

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
                row = conn.execute(
                    'SELECT * FROM conversation_summaries WHERE conversation_id = ?',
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
                if status != 'CASCADE_RUN_STATUS_RUNNING' and not_idle:
                    local_children = _probe_children_map(conn, native_id, app)
                best_summary = {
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

    return {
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
    if status == 'CASCADE_RUN_STATUS_RUNNING':
        summary['running'] = True
        summary['idle'] = False
    elif status == 'CASCADE_RUN_STATUS_IDLE':
        if not not_idle:
            summary['running'] = False
            summary['idle'] = True
        else:
            active = _has_active_background_work(
                cid, children_map, transcripts=transcripts, now=now, gemini_home=gemini_home,
            )
            summary['running'] = active
            summary['idle'] = not active
    else:
        if not not_idle:
            summary['running'] = False
            summary['idle'] = False
        else:
            active = _has_active_background_work(
                cid, children_map, transcripts=transcripts, now=now, gemini_home=gemini_home,
            )
            summary['running'] = active
            summary['idle'] = False

    parent_running = bool(summary.get('running'))
    subagent_activity_at = 0.0
    active_subagents = []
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

        is_active = child_running or (
            child_not_idle
            and desc_path is not None
            and has_active_background_task(desc_path, now=now, is_subagent=True)
        )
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

    if subagent_activity_at > 0:
        summary['subagent_activity_at'] = subagent_activity_at
    if parent_running and active_subagents:
        active_subagents.sort(key=lambda s: (s.get('updated_at') or 0.0, s.get('name') or ''), reverse=True)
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


def _annotation_view_times(base):
    """Read `last_user_view_time` from `<base>/<app>/annotations/<uuid>.pbtxt` (cached by mtime/size)."""
    view_times = {}
    for app in APP_DIRS:
        ann_dir = base / app / 'annotations'
        try:
            entries = list(ann_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.suffix != '.pbtxt':
                continue
            cid = entry.stem
            if not UUID_RE.fullmatch(cid):
                continue
            try:
                st = entry.lstat()
                if not stat.S_ISREG(st.st_mode) or st.st_size > 256 * 1024:
                    continue
                stamp = (st.st_mtime_ns, st.st_size)
            except OSError:
                continue
            key = str(entry)
            with _lock:
                cached = _annotation_cache.get(key)
            if cached is not None and cached[0] == stamp:
                ts = cached[1]
            else:
                ts = None
                try:
                    raw = entry.read_text(encoding='utf-8', errors='replace')
                    match = ANNOTATION_VIEW_TIME_RE.search(raw)
                    if match:
                        secs = int(match.group(1))
                        nanos = int(match.group(2) or 0)
                        if secs > 0:
                            ts = secs + (nanos / 1_000_000_000.0)
                except (OSError, ValueError):
                    ts = None
                with _lock:
                    _annotation_cache[key] = (stamp, ts)
            if isinstance(ts, (int, float)) and ts > view_times.get(cid, 0.0):
                view_times[cid] = ts
    return view_times


def discover_sessions(gemini_home=None):
    """Discover human Antigravity conversations from summaries DBs and brain transcripts.

    Returns `(sessions, subagent_ids)` where `sessions` is a list of metadata
    dicts sorted oldest-to-newest and `subagent_ids` is the set of native UUIDs
    proven to belong to subagents.
    """
    base = Path(gemini_home) if gemini_home else GEMINI_HOME
    summaries, subagents, children_map, failed_apps, present_apps = _scan_desktop_summaries_with_health(base)
    view_times = _annotation_view_times(base)
    transcripts = {}
    for app in APP_DIRS:
        brain = base / app / 'brain'
        try:
            entries = list(brain.iterdir())
        except OSError:
            continue
        for entry in entries:
            cid = entry.name
            if not UUID_RE.fullmatch(cid) or cid in subagents:
                continue
            logs = entry / '.system_generated' / 'logs'
            chosen = preferred_transcript(logs / 'transcript.jsonl') or preferred_transcript(logs / 'transcript_full.jsonl')
            if chosen is None:
                continue
            if is_subagent_transcript(chosen):
                subagents.add(cid)
                summaries.pop(cid, None)
                transcripts.pop(cid, None)
                continue
            try:
                mtime = chosen.stat().st_mtime
            except OSError:
                continue
            prev = transcripts.get(cid)
            if prev is None or mtime > prev[1]:
                transcripts[cid] = (chosen, mtime)
                with _lock:
                    _paths[cid] = chosen

    now = time.time()
    for cid, summary in summaries.items():
        _resolve_summary_activity(cid, summary, children_map, transcripts=transcripts, now=now, gemini_home=base)

    sessions = []
    for cid in sorted(set(summaries) | set(transcripts)):
        if cid in subagents:
            continue
        summary = summaries.get(cid) or {}
        chosen, mtime = transcripts.get(cid, (None, 0.0))
        prompt_title = first_title(chosen) if chosen else None
        summary_title = summary.get('summary_title')
        if not summary and not prompt_title:
            continue
        effective_title = summary_title or prompt_title or 'Antigravity 任务'
        ann_title, ann_archived = annotation_info(cid, base)
        if is_ignored_background_session(
            title=effective_title,
            extra_titles=(ann_title, prompt_title),
            prompt=prompt_title,
        ):
            subagents.add(cid)
            if not ann_archived:
                with _lock:
                    _unarchived_bg_ids.add(cid)
            continue
        created_at = (first_timestamp(chosen) if chosen else None) or summary.get('prompt_at') or summary.get('updated_at') or mtime
        updated_at = max(summary.get('updated_at') or 0.0, mtime or 0.0, created_at or 0.0)
        stats = turn_metrics_summary(chosen) if chosen else {}
        context = context_and_compaction_info(chosen) if chosen else {}
        activity_at = updated_at
        if context.get('checkpoint_at_tail'):
            activity_at = max(created_at, context.get('last_non_checkpoint_at') or 0.0)
        tail_info = inspect_transcript_tail(chosen) if chosen else {
            'exists': False,
            'tail_is_final_answer': False,
            'last_final_answer_at': 0.0,
            'tail_awaiting_reply': False,
            'tail_step_at': 0.0,
        }
        app_dir = next((name for name in APP_DIRS if chosen and name in chosen.parts), None) or summary.get('app_dir')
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
        bg_tasks = active_background_tasks(chosen, now=now) if chosen is not None else []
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
            if time.time() - last_activity >= 15.0:
                running = False
                idle = True
        item = {
            'native_session_id': cid,
            'title': summary_title or prompt_title or 'Antigravity 任务',
            'summary_title': summary_title,
            'cwd': summary.get('cwd'),
            'created_at': created_at,
            'updated_at': updated_at,
            'activity_at': activity_at,
            'prompt_at': summary.get('prompt_at'),
            'last_view_at': view_times.get(cid),
            'running': running,
            'idle': idle,
            'summary_known': bool(summary),
            'status_unknown': bool(status_unknown),
            'tail_is_final_answer': bool(tail_info['tail_is_final_answer']),
            'last_final_answer_at': float(tail_info['last_final_answer_at']),
            'tail_awaiting_reply': bool(tail_info['tail_awaiting_reply']),
            'archived': bool(ann_archived),
            'transcript_path': str(chosen) if chosen else None,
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
        sessions.append(item)
    sessions.sort(key=lambda row: (row.get('updated_at') or 0.0, row['native_session_id']))
    return sessions, subagents


def is_subagent_transcript(path):
    """Subagent conversations do not start with an explicit user or board prompt."""
    chosen = preferred_transcript(path)
    if chosen is None:
        return False
    try:
        with chosen.open('rb') as stream:
            raw = stream.readline(256 * 1024)
        if not raw or not raw.endswith(b'\n'):
            return False
        record = json.loads(raw)
        if not isinstance(record, dict):
            return False
        if record.get('step_index') != 0:
            return False
        if record.get('source') == 'USER_EXPLICIT':
            return False
        if _record_board_followup(record)[0] is not None:
            return False
        return True
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False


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


@lru_cache(maxsize=512)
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


def latest_final_answer_step(path):
    """Return the latest tool-less planner reply if it is the last meaningful step."""
    chosen = preferred_transcript(path)
    if chosen is None:
        return None
    last_record = None
    for window in (64 * 1024, 512 * 1024, 4 * 1024 * 1024):
        records, offset, _size = _read_tail_records(chosen, tail_bytes=window)
        for record in reversed(records):
            if record.get('type') in _MEANINGFUL_STEP_TYPES:
                last_record = record
                break
        if last_record is not None or offset == 0:
            break
    if not isinstance(last_record, dict):
        return None
    if (last_record.get('type') != 'PLANNER_RESPONSE'
            or last_record.get('source') not in {'MODEL', None}
            or last_record.get('status') == 'ERROR'):
        return None
    if last_record.get('tool_calls'):
        return None
    content = last_record.get('content')
    if not isinstance(content, str) or not content.strip():
        return None
    step_idx = last_record.get('step_index')
    if not isinstance(step_idx, int) or isinstance(step_idx, bool):
        step_idx = 0
    return (step_idx, content)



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
    cache_key = (str(resolved), st.st_size, st.st_mtime_ns)
    with _lock:
        if cache_key in _desktop_question_cache:
            cached = _desktop_question_cache[cache_key]
            return copy.deepcopy(cached) if cached is not None else None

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
        if len(_desktop_question_cache) >= _DESKTOP_QUESTION_CACHE_MAX:
            _desktop_question_cache.clear()
        _desktop_question_cache[cache_key] = copy.deepcopy(result) if result is not None else None
    return result


_board_turn_cache = {}
_BOARD_TURN_CACHE_MAX = 256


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
    cache_key = (str(resolved), st.st_size, st.st_mtime_ns)
    with _lock:
        if cache_key in _board_turn_cache:
            return _board_turn_cache[cache_key]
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
        if len(_board_turn_cache) >= _BOARD_TURN_CACHE_MAX:
            _board_turn_cache.clear()
        _board_turn_cache[cache_key] = found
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
