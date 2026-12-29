"""Read Claude Code transcripts and desktop display metadata (read only).

Transcripts live in ~/.claude/projects/<encoded cwd>/<session uuid>.jsonl and
are written by the original host. The board only reads them; it never writes
there and never reads anything else from the host's private stores except the
desktop App's per-session display metadata (title, archive flag, local id).
"""
import base64
import binascii
import json
import os
from pathlib import Path
import re
import threading

import cli_continuations
from claude_followups import BOARD_QUESTION_GUIDANCE
from observed_sessions import clean_model_name
from tatai.core.prompts import clean_automatic_title
from tatai.core.hook_protocol import extract_leading_request_id

PROJECTS_DIR = Path.home() / '.claude' / 'projects'
DESKTOP_SESSIONS_DIR = Path.home() / 'Library' / 'Application Support' / 'Claude' / 'claude-code-sessions'
PLAN_USAGE_PATH = DESKTOP_SESSIONS_DIR.parent / 'plan-usage-history.json'
PLAN_WINDOWS = (('fh', 300), ('sd', 10080))  # five-hour and seven-day utilization, in percent
UUID_RE = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')
LOCAL_ID_RE = re.compile(r'^local_[A-Za-z0-9-]{1,64}$')
IMAGE_TYPES = {'image/png', 'image/jpeg', 'image/webp', 'image/gif'}
BOARD_MARKER = '【看板追问】'
STOP_FEEDBACK = 'Stop hook feedback:\n'
PROMISED_QUESTION_CARD_RE = re.compile(
    r'(?:请|先|待你)[^。\n]{0,36}(?:问题卡片|提问卡片|下方卡片|选项卡片)'
    r'|在(?:下方)?(?:问题卡片|提问卡片|下方卡片|选项卡片)[^。\n]{0,24}(?:确认|选择|作答|勾选|拍板)'
    r'|请(?:在下方)?[^。\n]{0,45}(?:确认|选择|拍板)[^。\n]{0,36}(?:细节|细节点|问题|选项|方案|事项)[：:]\s*$'
)
HIDDEN_USER_PREFIXES = ('<task-notification>', '<local-command', '<command-name>', '<command-message>',
                        '<system-reminder>', '<session-board-app-sync>', '[Request interrupted by user', '[Image: source:',
                        'This session is being continued from a previous conversation that ran out of context.')
MAX_IMAGE_BYTES = 15 * 1024 * 1024

_cache_lock = threading.Lock()
_paths = {}
_desktop_metadata_lock = threading.Lock()
_desktop_metadata_cache = {}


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


def known_transcript(native_id, hint=None):
    """Like find_transcript, but never searches: cheap enough for every list refresh."""
    if not isinstance(native_id, str) or not UUID_RE.fullmatch(native_id):
        return None
    for candidate in ([Path(hint)] if hint else []) + [_paths.get(native_id)]:
        if candidate and candidate.name == native_id + '.jsonl':
            return candidate
    return None


BOARD_REQUEST = re.compile(r'\n<session-board-request>([A-Za-z0-9_-]{8,100})</session-board-request>\n')


def _board_followup(text, async_rewake=False, request_id=None):
    """Board text from legacy feedback or a trusted async hook wrapper."""
    if async_rewake:
        # A SessionStart hook (no matcher, so any source) that wakes a reopened, cleared or
        # compacted session keeps the Stop feedback label but names its source in the command.
        wrapper = re.fullmatch(
            r'<task-notification>\n<summary>(?P<event>Stop|SessionStart) hook feedback</summary>\n'
            r'</task-notification>\n<system-reminder>\n'
            r'(?P=event) hook blocking error from command "(?:(?P=event)|(?P<resume>SessionStart:(?:startup|resume|clear|compact)))": '
            r'(?P<reason>.*?)\n{1,2}'
            r'</system-reminder>', text, flags=re.DOTALL)
        if wrapper is None or (wrapper['resume'] and wrapper['event'] != 'Stop'):
            return None
        text = wrapper['reason']
        if not text.startswith(BOARD_MARKER):
            return None
    if text.startswith(STOP_FEEDBACK):
        text = text[len(STOP_FEEDBACK):]
    text = text.lstrip()
    if not text.startswith(BOARD_MARKER):
        return None
    text = text[len(BOARD_MARKER):]
    envelope = re.match(r'\n<session-board-request>([A-Za-z0-9_-]{8,100})</session-board-request>\n', text)
    if request_id is not None and (envelope is None or envelope[1] != request_id):
        return None
    if envelope:
        return text[envelope.end():].removeprefix(BOARD_QUESTION_GUIDANCE)
    return text.lstrip('\n')


def _human(record):
    """True for a user line from the person, not host plumbing.

    Desktop sessions mark these origin.kind == 'human'; `claude -p` writes no
    origin at all (turnOrigin 'sdk'). Other origins (channels, host-injected
    notices) and meta lines are never the person's words.
    """
    if (
        record.get('isSidechain')
        or record.get('type') != 'user'
        or record.get('isMeta')
        or record.get('isCompactSummary')
        or record.get('isVisibleInTranscriptOnly')
    ):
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


WRAP_UP_TOOL = 'mcp__ccd_turn__wrap_up'
APP_ACTIONS = {'commit': '提交', 'create_pr': '创建 PR', 'merge': '合并', 'fix_ci': '修复 CI',
               'address_comments': '处理评论', 'resolve_conflicts': '解决冲突', 'verify': '验证',
               'archive': '归档', 'new_session': '新会话'}


def next_step(value):
    """The desktop app's next-step box: recap, one question and reply buttons."""
    if not isinstance(value, dict):
        return None
    text = lambda key, limit: value[key].strip()[:limit] if isinstance(value.get(key), str) else ''
    recap, ask = text('recap', 1000), text('ask', 300)
    actions = []
    for action in value.get('actions') if isinstance(value.get('actions'), list) else []:
        if not isinstance(action, dict):
            continue
        app = action.get('action') if action.get('action') in APP_ACTIONS else None
        label = action.get('label').strip()[:40] if isinstance(action.get('label'), str) else ''
        if app:
            actions.append({'label': APP_ACTIONS[app], 'app_action': app})
        elif label:
            actions.append({'label': label})
        if len(actions) == 2:
            break
    if not ask:
        return None  # a recap alone is only the sidebar status; the app draws no box
    return {'recap': recap, 'ask': ask, 'actions': actions}


def promised_uncalled_question_card(text):
    """Return True when the tail of an assistant reply directs the user to confirm/choose in a question card."""
    if not isinstance(text, str):
        return False
    tail = text.strip()[-360:]
    if not tail:
        return False
    return bool(PROMISED_QUESTION_CARD_RE.search(tail))


def _calls_ask_question(parts):
    if not isinstance(parts, list):
        return False
    return any(
        isinstance(p, dict) and p.get('type') == 'tool_use' and p.get('name') == 'AskUserQuestion'
        for p in parts
    )


def _parse_ask_question_result(record):
    tur = record.get('toolUseResult')
    if not isinstance(tur, dict):
        return None
    answers = tur.get('answers')
    if not isinstance(answers, dict) or not answers:
        return None
    ordered_questions = []
    seen = set()
    raw_questions = tur.get('questions')
    if isinstance(raw_questions, list):
        for q in raw_questions:
            if not isinstance(q, dict):
                continue
            qtext = q.get('question')
            if isinstance(qtext, str) and qtext in answers and qtext not in seen:
                seen.add(qtext)
                ordered_questions.append(qtext)
    for qtext in answers:
        if isinstance(qtext, str) and qtext not in seen:
            seen.add(qtext)
            ordered_questions.append(qtext)
    chunks = []
    for qtext in ordered_questions:
        ans = answers.get(qtext)
        if ans is None:
            continue
        ans_text = (
            ', '.join(str(x).strip() for x in ans if str(x).strip())
            if isinstance(ans, list)
            else str(ans).strip()
        )
        if not ans_text:
            continue
        clean_q = qtext.strip().rstrip('：:')
        chunks.append(f'{clean_q}\n回答：{ans_text}' if clean_q else f'回答：{ans_text}')
    return '\n\n'.join(chunks) if chunks else None


def parse_line(record):
    """Map one transcript line to a board message dict, or None.

    Returned images are (part_index, media_type) pairs; the caller assigns URLs.
    """
    if (
        not isinstance(record, dict)
        or record.get('isSidechain')
        or record.get('isCompactSummary')
        or record.get('isVisibleInTranscriptOnly')
    ):
        return None
    kind = record.get('type')
    message = record.get('message')
    if kind not in {'user', 'assistant'} or not isinstance(message, dict):
        return None
    content = message.get('content')
    timestamp = record.get('timestamp')
    raw_ep = record.get('entrypoint')
    entrypoint = raw_ep.strip() if isinstance(raw_ep, str) and raw_ep.strip() else None
    if kind == 'assistant':
        parts = content if isinstance(content, list) else []
        texts = [p['text'].strip() for p in parts if isinstance(p, dict) and p.get('type') == 'text'
                 and isinstance(p.get('text'), str) and p['text'].strip()]
        step = next((next_step(p.get('input')) for p in parts if isinstance(p, dict)
                     and p.get('type') == 'tool_use' and p.get('name') == WRAP_UP_TOOL), None)
        asks_question = _calls_ask_question(parts)
        if not texts and not step:
            return None
        item = {'role': 'assistant', 'text': '\n\n'.join(texts), 'timestamp': timestamp, 'images': [],
                'board': False, 'message_id': message.get('id'), 'next_step': step}
        usage = _extract_claude_usage(message.get('usage'))
        if usage is not None:
            item['_usage'] = usage
            if message.get('id'):
                item['_usage_key'] = message['id']
        if asks_question:
            item['asks_question'] = True
        if entrypoint:
            item['entrypoint'] = entrypoint
        return item
    # user lines
    answer_text = _parse_ask_question_result(record)
    if answer_text:
        item = {'role': 'user', 'text': answer_text, 'timestamp': timestamp, 'images': [],
                'board': False, 'message_id': None}
        if entrypoint:
            item['entrypoint'] = entrypoint
        return item
    if isinstance(content, str):
        parts = [{'type': 'text', 'text': content}]
    elif isinstance(content, list):
        parts = content
    else:
        return None
    texts, images, board, request_id = [], [], False, None
    origin = record.get('origin')
    async_rewake = (isinstance(origin, dict) and origin.get('kind') == 'task-notification'
                    and origin.get('producer') == 'session-task')
    for index, part in enumerate(parts):
        if not isinstance(part, dict):
            continue
        if part.get('type') == 'text' and isinstance(part.get('text'), str):
            value = part['text'].strip()
            followup = _board_followup(value) if record.get('isMeta') else None
            if followup is None and async_rewake:
                followup = _board_followup(value, async_rewake=True)
            if followup is not None:
                texts.append(followup)
                board = True
                envelope = BOARD_REQUEST.search(value)
                request_id = request_id or (envelope[1] if envelope else None)
            elif _human(record) and value and not value.startswith(HIDDEN_USER_PREFIXES):
                leading_id = extract_leading_request_id(value)
                if leading_id:
                    request_id = request_id or leading_id
                    value = value.replace(f'<session-board-request>{leading_id}</session-board-request>', '', 1).lstrip()
                    board = True
                cleaned = cli_continuations.strip_handoff(value).strip()
                if cleaned:
                    texts.append(cleaned)
        elif part.get('type') == 'image' and _human(record):
            source = part.get('source') or {}
            if source.get('type') == 'base64' and source.get('media_type') in IMAGE_TYPES:
                images.append((index, source['media_type']))
    if not texts and not images:
        return None
    item = {'role': 'user', 'text': '\n\n'.join(texts), 'timestamp': timestamp, 'images': images,
            'board': board, 'message_id': None}
    if request_id:
        item['request_id'] = request_id  # the board's own id for this send, so its placeholder can be matched exactly
    if entrypoint:
        item['entrypoint'] = entrypoint
    return item


def rewake_receipt_matches(path, prompt_id, request_id):
    """Prove this host prompt received this board request from its transcript.

    Only complete, trusted root async hook records count. An unfinished final
    JSONL record cannot prove delivery; earlier complete receipts remain valid.
    """
    if (not isinstance(prompt_id, str) or not prompt_id.strip()
            or not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,100}', request_id)):
        return False
    try:
        with Path(path).open('rb') as stream:
            for raw in stream:
                if not raw.endswith(b'\n'):
                    break
                try:
                    record = json.loads(raw)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if (not isinstance(record, dict) or record.get('type') != 'user'
                        or record.get('isSidechain') or record.get('promptId') != prompt_id):
                    continue
                origin, message = record.get('origin'), record.get('message')
                if (not isinstance(origin, dict) or origin.get('kind') != 'task-notification'
                        or origin.get('producer') != 'session-task' or not isinstance(message, dict)):
                    continue
                content = message.get('content')
                parts = [{'type': 'text', 'text': content}] if isinstance(content, str) else content
                for part in parts if isinstance(parts, list) else []:
                    if (not isinstance(part, dict) or part.get('type') != 'text'
                            or not isinstance(part.get('text'), str)):
                        continue
                    prompt = _board_followup(part['text'].strip(), async_rewake=True, request_id=request_id)
                    if prompt is not None and prompt.strip():
                        return True
    except (OSError, TypeError, ValueError):
        return False
    return False


def read_messages(path, offset=0, last_entrypoint=None, state=None):
    """Parse complete lines from offset. Returns (messages, new_offset).

    Each message carries 'line' = (byte offset, byte length) so images can be
    read back lazily without holding base64 payloads in memory.
    """
    messages = []
    current_entrypoint = last_entrypoint
    can_attach_ask = False
    if isinstance(state, dict):
        if current_entrypoint is None:
            current_entrypoint = state.get('last_entrypoint')
        can_attach_ask = bool(state.get('can_attach_ask'))
    try:
        size = path.stat().st_size
        if size < offset:
            offset = 0
            current_entrypoint = None
            can_attach_ask = False
            if isinstance(state, dict):
                state['last_entrypoint'] = None
                state['can_attach_ask'] = False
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
        if isinstance(record, dict) and not record.get('isSidechain'):
            raw_ep = record.get('entrypoint')
            if isinstance(raw_ep, str) and raw_ep.strip():
                current_entrypoint = raw_ep.strip()
        item = parse_line(record)
        if item:
            if not item.get('entrypoint') and current_entrypoint:
                item['entrypoint'] = current_entrypoint
            item['line'] = (start, len(raw))
            messages.append(item)
            if item['role'] == 'assistant' and item.get('text'):
                can_attach_ask = True
            else:
                can_attach_ask = False
        elif isinstance(record, dict) and not record.get('isSidechain'):
            kind = record.get('type')
            if kind == 'user':
                can_attach_ask = False
            elif kind == 'assistant':
                parts = (record.get('message') or {}).get('content')
                if _calls_ask_question(parts) and can_attach_ask:
                    target = None
                    if messages and messages[-1].get('role') == 'assistant' and messages[-1].get('text'):
                        target = messages[-1]
                    elif (not messages and isinstance(state, dict) and isinstance(state.get('items'), list)
                          and state['items'] and state['items'][-1].get('role') == 'assistant'
                          and state['items'][-1].get('text')):
                        target = state['items'][-1]
                    if target is not None:
                        target['asks_question'] = True
                    can_attach_ask = False
    if isinstance(state, dict):
        state['last_entrypoint'] = current_entrypoint
        state['can_attach_ask'] = can_attach_ask
    return messages, offset + last_newline + 1


def with_phases(messages, open_turn=False):
    """Last assistant text before the next user message is the final answer.

    While the host still runs the latest turn (`open_turn`), its newest text is
    only progress unless it calls `AskUserQuestion` or promises a question card.

    A next-step box belongs under its turn's final answer, like in the app. It
    is still answerable only while no person prompt has followed it.
    """
    result, step, step_meta = [], None, {}
    def settle(answered):
        nonlocal step, step_meta
        if step is None:
            return
        box = dict(step, active=not answered and bool(step.get('actions')))
        final = None
        for m in reversed(result):
            if m['role'] == 'user':
                break
            if m['phase'] == 'final_answer':
                final = m
                break
        if final is not None:
            final['next_step'] = box
        else:
            synthetic = {'role': 'assistant', 'text': '', 'timestamp': None, 'images': [],
                         'phase': 'final_answer', 'next_step': box}
            if 'reply_source' in step_meta:
                synthetic['reply_source'] = step_meta['reply_source']
            if 'via_cli' in step_meta:
                synthetic['via_cli'] = step_meta['via_cli']
            result.append(synthetic)
        step, step_meta = None, {}
    for index, original in enumerate(messages):
        item = dict(original)
        if item['role'] == 'user':
            settle(True)
        tool_only = bool(item.get('tool_only')) and not item.get('text')
        if not tool_only:
            item.pop('tool_only', None)
        asks_question = bool(item.pop('asks_question', False))
        box_only = item['role'] == 'assistant' and bool(item.get('next_step')) and not item.get('text')
        if item.get('next_step'):
            step = item['next_step']
            step_meta = {key: item[key] for key in ('reply_source', 'via_cli') if key in item}
        item.pop('next_step', None)
        if box_only:
            continue
        if item['role'] == 'assistant':
            if tool_only:
                item['phase'] = 'commentary'
            else:
                later_real = None
                followed_by_tool_ask = False
                for rest in messages[index + 1:]:
                    if rest.get('next_step') and not rest.get('text'):
                        continue
                    if rest['role'] == 'user':
                        later_real = 'user'
                        break
                    if rest['role'] == 'assistant':
                        rest_tool_only = bool(rest.get('tool_only')) and not rest.get('text')
                        if not rest_tool_only:
                            later_real = 'assistant'
                            break
                        if rest.get('asks_question'):
                            followed_by_tool_ask = True
                is_final = (
                    asks_question
                    or followed_by_tool_ask
                    or later_real == 'user'
                    or (later_real is None and (not open_turn or promised_uncalled_question_card(item.get('text') or '')))
                )
                item['phase'] = 'final_answer' if is_final else 'commentary'
        else:
            item['phase'] = None
        result.append(item)
    settle(False)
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


EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')


def _extract_claude_usage(raw):
    """Normalize a Claude assistant `message.usage` dict, or None when absent."""
    if not isinstance(raw, dict):
        return None
    keys = (
        ('input_tokens', 'input_tokens'),
        ('cache_read_input_tokens', 'cache_read_tokens'),
        ('cache_creation_input_tokens', 'cache_write_tokens'),
        ('output_tokens', 'output_tokens'),
    )
    vals = {}
    has_any = False
    for src, dst in keys:
        v = raw.get(src)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            vals[dst] = v
            has_any = True
        else:
            vals[dst] = 0
    if not has_any:
        return None
    vals['total_tokens'] = vals['input_tokens'] + vals['cache_read_tokens'] + vals['cache_write_tokens'] + vals['output_tokens']
    return vals


def _parse_iso_ts(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) / 1000.0 if value > 1e11 else float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        from datetime import datetime
        return datetime.fromisoformat(value.strip().replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def _claude_context_limit(model, context_tokens=None):
    low = (model or '').lower()
    if '[1m]' in low or '1m' in low:
        return 1_000_000
    if (
        'opus-5' in low
        or 'fable-5' in low
        or 'sonnet-5' in low
        or (isinstance(context_tokens, int) and not isinstance(context_tokens, bool) and context_tokens > 200_000)
    ):
        return 1_000_000
    return 200_000


def turn_metrics_summary(path):
    """Detailed latest-turn metrics and context watermark for Claude."""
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
    usage_by_id, model, effort = {}, None, None
    turn_start_ts, last_asst_ts = None, None
    context_tokens, compaction_count, last_compaction_at = None, 0, None
    just_saw_compact_boundary = False
    for raw in lines:
        try:
            record = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict) or record.get('isSidechain'):
            continue
        if record.get('type') == 'system' and record.get('subtype') == 'compact_boundary':
            compaction_count += 1
            ts = _parse_iso_ts(record.get('timestamp'))
            if ts is not None:
                last_compaction_at = ts
            just_saw_compact_boundary = True
            continue
        if record.get('isCompactSummary') is True:
            ts = _parse_iso_ts(record.get('timestamp'))
            if not just_saw_compact_boundary:
                compaction_count += 1
            if ts is not None and (not just_saw_compact_boundary or last_compaction_at is None):
                last_compaction_at = ts
            just_saw_compact_boundary = False
            continue
        if _person_prompt(record):
            usage_by_id = {}
            turn_start_ts = _parse_iso_ts(record.get('timestamp'))
            last_asst_ts = None
            just_saw_compact_boundary = False
            continue
        if record.get('type') != 'assistant':
            continue
        just_saw_compact_boundary = False
        ts = _parse_iso_ts(record.get('timestamp'))
        if ts is not None and (last_asst_ts is None or ts >= last_asst_ts):
            last_asst_ts = ts
        message = record.get('message') or {}
        if not isinstance(message, dict):
            continue
        raw_msg_model = message.get('model')
        cleaned_model = clean_model_name(raw_msg_model) or clean_model_name(record.get('model'))
        if cleaned_model:
            model = cleaned_model
        raw_model_check = raw_msg_model if raw_msg_model is not None else record.get('model')
        is_synthetic = (
            isinstance(raw_model_check, str)
            and bool(raw_model_check.strip())
            and clean_model_name(raw_model_check) is None
        )
        if record.get('effort') in EFFORTS:
            effort = record['effort']
        norm = _extract_claude_usage(message.get('usage'))
        if norm is not None and not is_synthetic:
            ctx_size = norm['input_tokens'] + norm['cache_read_tokens'] + norm['cache_write_tokens']
            if ctx_size > 0:
                context_tokens = ctx_size
        if norm is not None and message.get('id'):
            usage_by_id[message['id']] = norm
    result = {
        'context_limit': _claude_context_limit(model, context_tokens),
        'compaction_count': compaction_count,
    }
    if context_tokens is not None:
        result['context_tokens'] = context_tokens
    if last_compaction_at is not None:
        result['last_compaction_at'] = last_compaction_at
    if model:
        result['model'] = model[:150]
    if effort:
        result['effort'] = effort
    if isinstance(turn_start_ts, float) and turn_start_ts > 0:
        result['turn_started_at'] = turn_start_ts
    if usage_by_id:
        tot_in = sum(u['input_tokens'] for u in usage_by_id.values())
        tot_cr = sum(u['cache_read_tokens'] for u in usage_by_id.values())
        tot_cw = sum(u['cache_write_tokens'] for u in usage_by_id.values())
        tot_out = sum(u['output_tokens'] for u in usage_by_id.values())
        total = tot_in + tot_cr + tot_cw + tot_out
        result['last_turn_tokens'] = total
        result['last_turn_usage'] = {
            'total_tokens': total,
            'input_tokens': tot_in,
            'cache_read_tokens': tot_cr,
            'cache_write_tokens': tot_cw,
            'output_tokens': tot_out,
            'steps': len(usage_by_id),
        }
    if isinstance(turn_start_ts, float) and isinstance(last_asst_ts, float) and last_asst_ts >= turn_start_ts:
        delta_ms = round((last_asst_ts - turn_start_ts) * 1000)
        if 0 <= delta_ms <= 24 * 3600 * 1000:
            result['last_turn_duration_ms'] = int(delta_ms)
    return result


def turn_stats(path):
    """Model and token use of the latest turn (since the last human message).

    Tokens follow the board's Codex convention: the sum over model requests of
    input (including cache reads/writes) plus output, each request counted once.
    """
    summary = turn_metrics_summary(path)
    result = {}
    for key in ('model', 'effort', 'last_turn_tokens'):
        if key in summary:
            result[key] = summary[key]
    return result


def _desktop_entries(directory, *, directories_only=False):
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    if not directories_only or entry.is_dir():
                        yield entry
                except OSError:
                    continue
    except OSError:
        pass


def _read_desktop_metadata(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    native, local_id = data.get('cliSessionId'), data.get('sessionId')
    if not isinstance(native, str) or not UUID_RE.fullmatch(native):
        return None
    item = {}
    if isinstance(local_id, str) and LOCAL_ID_RE.fullmatch(local_id):
        item['desktop_local_id'] = local_id
    if title := clean_automatic_title(data.get('title')):
        item['title'] = title[:500]
    if isinstance(data.get('isArchived'), bool):
        item['archived'] = data['isArchived']
    return native, item


def desktop_metadata_with_revision(root=None):
    """Return a copy of desktop metadata and its revision for this root."""
    root = Path(root or DESKTOP_SESSIONS_DIR).absolute()
    with _desktop_metadata_lock:
        previous, metadata, revision = _desktop_metadata_cache.get(root, ({}, {}, 0))
        files = {}
        for account in _desktop_entries(root, directories_only=True):
            for organization in _desktop_entries(account.path, directories_only=True):
                for entry in _desktop_entries(organization.path):
                    if not (entry.name.startswith('local_') and entry.name.endswith('.json')):
                        continue
                    try:
                        stat = entry.stat()
                        stamp = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
                        cached = previous.get(entry.path)
                        if cached is not None and stamp == cached[0]:
                            files[entry.path] = cached
                            continue
                        item = _read_desktop_metadata(entry.path) if stat.st_size <= 2 * 1024 * 1024 else None
                    except OSError:
                        # Retry transient failures on the next scan.
                        continue
                    files[entry.path] = (stamp, item)
        # Preserve the last entry's precedence if two files name the same session.
        if files != previous or list(files) != list(previous):
            metadata = dict(item for _, item in files.values() if item is not None)
            revision += 1
        _desktop_metadata_cache[root] = files, metadata, revision
        return {native: item.copy() for native, item in metadata.items()}, revision


def desktop_metadata(root=None):
    """Map Claude session UUID -> desktop display metadata. Best effort only."""
    return desktop_metadata_with_revision(root)[0]


def plan_usage(path=None):
    """Latest Claude plan usage the desktop app sampled, as remaining percentages.

    The app keeps these samples beside its session metadata; no credential is
    read and nothing is fetched. Returns None when no sample is available.
    """
    try:
        data = json.loads((path or PLAN_USAGE_PATH).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    samples = data.get('samples') if isinstance(data, dict) else None
    for sample in reversed(samples if isinstance(samples, list) else []):
        usage = sample.get('u') if isinstance(sample, dict) else None
        when = sample.get('t') if isinstance(sample, dict) else None
        if not isinstance(usage, dict) or not isinstance(when, (int, float)) or isinstance(when, bool):
            continue
        windows = [{'windowDurationMins': minutes, 'remainingPercent': max(0, min(100, 100 - usage[key]))}
                   for key, minutes in PLAN_WINDOWS
                   if isinstance(usage.get(key), (int, float)) and not isinstance(usage.get(key), bool)]
        if windows:
            return {'windows': windows, 'sampledAt': when / 1000}
    return None


def board_plan_usage(path):
    """Plan usage recorded by the status line or `/usage` PTY sampler (claude_statusline.py)."""
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    when = data.get('sampledAt')
    if not isinstance(when, (int, float)) or isinstance(when, bool):
        return None
    windows = []
    for item in data.get('windows') or []:
        if not isinstance(item, dict):
            continue
        minutes, remaining = item.get('windowDurationMins'), item.get('remainingPercent')
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (minutes, remaining)):
            continue
        window = {'windowDurationMins': minutes, 'remainingPercent': max(0, min(100, remaining))}
        resets_at = item.get('resetsAt')
        if isinstance(resets_at, (int, float)) and not isinstance(resets_at, bool):
            window['resetsAt'] = resets_at
        windows.append(window)
    if not windows:
        return None
    result = {'windows': windows, 'sampledAt': when}
    extra = []
    for item in data.get('extraModels') or []:
        if not isinstance(item, dict):
            continue
        model = item.get('model')
        remaining = item.get('remainingPercent')
        if not isinstance(model, str) or not model.strip():
            continue
        if not isinstance(remaining, (int, float)) or isinstance(remaining, bool):
            continue
        entry = {'model': model.strip()[:80], 'remainingPercent': max(0, min(100, remaining))}
        resets_at = item.get('resetsAt')
        if isinstance(resets_at, (int, float)) and not isinstance(resets_at, bool):
            entry['resetsAt'] = resets_at
        extra.append(entry)
    if extra:
        result['extraModels'] = extra
    return result


def latest_plan_usage(board_path, app_path=None):
    """The newer of the desktop App's sample and the board sessions' status line sample."""
    samples = [usage for usage in (board_plan_usage(board_path), plan_usage(app_path)) if usage]
    return max(samples, key=lambda usage: usage['sampledAt']) if samples else None

