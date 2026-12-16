"""Normalize Google Antigravity Hook events for this board.

The original Antigravity App / IDE / CLI session keeps execution. Decisions
(follow-up delivery via Stop, standby, remote approval/answers, stop) are made
by the server from this normalized event; see server.Handler.antigravity_decide.
"""
from collections import OrderedDict
import json
from pathlib import Path
import re
import stat
import threading

import cli_continuations
from observed_sessions import clean_model_name
import session_hosts
from tatai.core.hook_protocol import bounded_tool_response

EVENTS = frozenset({'SessionStart', 'PreInvocation', 'PostInvocation', 'PreToolUse', 'PostToolUse', 'Stop'})
UUID_RE = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')
APP_DIRS = ('antigravity', 'antigravity-ide', 'antigravity-cli')
USER_REQUEST_RE = re.compile(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', re.DOTALL)
STRIP_TAGS_RE = re.compile(r'<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>', re.DOTALL)
ANNOTATION_TITLE_RE = re.compile(r'\btitle\s*:\s*"((?:[^"\\]|\\.)*)"')
ANNOTATION_ARCHIVED_RE = re.compile(r'\barchived\s*:\s*true\b', re.IGNORECASE)
_ANNOTATION_INFO_CACHE = OrderedDict()
_ANNOTATION_INFO_CACHE_MAX = 8192
_ANNOTATION_INFO_LOCK = threading.Lock()


def _text(value, limit):
    return value[:limit] if isinstance(value, str) else None


def clean_user_input(raw_input):
    """Extract the user's actual prompt text from Antigravity's wrapper tags."""
    if not isinstance(raw_input, str):
        return None
    match = USER_REQUEST_RE.search(raw_input)
    if match:
        value = cli_continuations.strip_handoff(match.group(1)).strip()
        return value[:16000] if value else None
    cleaned = cli_continuations.strip_handoff(STRIP_TAGS_RE.sub('', raw_input)).strip()
    return cleaned[:16000] if cleaned else None


def _protocol_user_input(raw_input):
    if not isinstance(raw_input, str):
        return None
    remainder = raw_input
    while prefix := STRIP_TAGS_RE.match(remainder.lstrip()):
        remainder = prefix.string[prefix.end():]
    request = USER_REQUEST_RE.match(remainder.lstrip())
    return request.group(1) if request else remainder


def allowed_brain_roots(gemini_home=None):
    if gemini_home is None:
        import sys
        _agy_mod = sys.modules.get('antigravity_sessions')
        gemini_home = getattr(_agy_mod, 'GEMINI_HOME', None)
    base = Path(gemini_home) if gemini_home else (Path.home() / '.gemini')
    roots = []
    for name in APP_DIRS:
        candidate = base / name / 'brain'
        try:
            roots.append(candidate.resolve())
        except OSError:
            roots.append(candidate)
    return roots


def annotation_info(native_id, gemini_home=None):
    """Read `(title, archived)` from Antigravity's `annotations/<uuid>.pbtxt` if present."""
    if not isinstance(native_id, str) or not UUID_RE.fullmatch(native_id):
        return None, False
    if gemini_home is None:
        import sys
        _agy_mod = sys.modules.get('antigravity_sessions')
        gemini_home = getattr(_agy_mod, 'GEMINI_HOME', None)
    base = Path(gemini_home) if gemini_home else (Path.home() / '.gemini')
    found_title = None
    found_archived = False
    for name in APP_DIRS:
        pb = base / name / 'annotations' / f'{native_id}.pbtxt'
        try:
            st = pb.stat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > 256 * 1024:
                continue
        except OSError:
            continue
        cache_key = str(pb)
        stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
        with _ANNOTATION_INFO_LOCK:
            cached = _ANNOTATION_INFO_CACHE.get(cache_key)
            if cached is not None and cached[0] == stamp:
                _ANNOTATION_INFO_CACHE.move_to_end(cache_key)
                file_title, file_archived = cached[1]
            else:
                cached = None
        if cached is None:
            try:
                raw = pb.read_text(encoding='utf-8', errors='replace')
            except OSError:
                continue
            file_archived = bool(ANNOTATION_ARCHIVED_RE.search(raw))
            file_title = None
            m = ANNOTATION_TITLE_RE.search(raw)
            if m and m.group(1).strip():
                file_title = m.group(1).replace('\\"', '"').replace('\\\\', '\\').strip()[:200]
            with _ANNOTATION_INFO_LOCK:
                _ANNOTATION_INFO_CACHE[cache_key] = (stamp, (file_title, file_archived))
                _ANNOTATION_INFO_CACHE.move_to_end(cache_key)
                while len(_ANNOTATION_INFO_CACHE) > _ANNOTATION_INFO_CACHE_MAX:
                    _ANNOTATION_INFO_CACHE.popitem(last=False)
        if file_archived:
            found_archived = True
        if found_title is None and file_title is not None:
            found_title = file_title
    return found_title, found_archived


def is_isolated_or_ephemeral_transcript(raw, native_id, gemini_home=None):
    """True when the Hook explicitly comes from an ephemeral or isolated non-default `--app-data-dir` run."""
    if not isinstance(raw, dict) or 'transcriptPath' not in raw:
        return False
    if raw.get('launchId') or raw.get('cliRunner'):
        return False
    value = raw.get('transcriptPath')
    if not isinstance(value, str) or not value.strip():
        return True
    try:
        resolved = Path(value).expanduser().resolve()
    except OSError:
        return False
    expected_tail = (native_id, '.system_generated', 'logs', resolved.name)
    if resolved.name in {'transcript.jsonl', 'transcript_full.jsonl'} and resolved.parts[-4:] == expected_tail:
        if not any(root in resolved.parents for root in allowed_brain_roots(gemini_home)):
            return True
    return False


def transcript_path(raw, native_id, gemini_home=None):
    """Accept only an Antigravity host's own transcript file for this exact conversation."""
    value = raw.get('transcriptPath')
    if not isinstance(value, str) or not value.strip():
        return None
    expanded = Path(value).expanduser()
    try:
        resolved = expanded.resolve()
    except OSError:
        return None
    if resolved.name not in {'transcript.jsonl', 'transcript_full.jsonl'}:
        return None
    expected_tail = (native_id, '.system_generated', 'logs', resolved.name)
    if resolved.parts[-4:] != expected_tail:
        return None
    if not any(root in resolved.parents for root in allowed_brain_roots(gemini_home)):
        return None
    return str(resolved)


def _workspace_cwd(raw):
    cwd = raw.get('cwd')
    if isinstance(cwd, str) and cwd.startswith('/'):
        return cwd[:4096]
    paths = raw.get('workspacePaths')
    if isinstance(paths, list):
        for item in paths:
            if isinstance(item, str) and item.startswith('/'):
                return item[:4096]
    return None


def normalize(raw, *, gemini_home=None):
    if not isinstance(raw, dict):
        raise ValueError('Antigravity Hook 输入必须是对象')
    name = raw.get('hookEventName')
    if name not in EVENTS:
        raise ValueError('不支持的 Antigravity Hook')
    native = raw.get('conversationId')
    if not isinstance(native, str) or not UUID_RE.fullmatch(native):
        raise ValueError('无效的 Antigravity 会话 ID')
    cwd = _workspace_cwd(raw)
    sid = session_hosts.register('antigravity', native, cwd)
    tool_call = raw.get('toolCall') if isinstance(raw.get('toolCall'), dict) else {}
    tool_name = _text(tool_call.get('name'), 200)
    tool_args = tool_call.get('args') if isinstance(tool_call.get('args'), dict) else None
    if tool_args is not None and len(json.dumps(tool_args, ensure_ascii=False)) > 256 * 1024:
        tool_args = None
    tool_response = None
    if name == 'PostToolUse':
        value = next((raw[key] for key in ('toolResponse', 'toolResult', 'toolOutput', 'tool_response') if key in raw),
                     tool_call.get('result'))
        tool_response = bounded_tool_response(value)
    termination = _text(raw.get('terminationReason'), 80) or ''
    raw_error = _text(raw.get('error'), 500)
    error = None
    if name == 'Stop':
        if termination.upper() == 'ERROR' or (raw_error and raw_error.strip()):
            error = (raw_error or '').strip() or '执行出错'
    fully_idle = raw.get('fullyIdle')
    if not isinstance(fully_idle, bool):
        fully_idle = True
    invocation_num = raw.get('invocationNum') if isinstance(raw.get('invocationNum'), int) and not isinstance(raw.get('invocationNum'), bool) else None
    execution_num = raw.get('executionNum') if isinstance(raw.get('executionNum'), int) and not isinstance(raw.get('executionNum'), bool) else None
    step_idx = raw.get('stepIdx') if isinstance(raw.get('stepIdx'), int) and not isinstance(raw.get('stepIdx'), bool) else None
    launch_id = raw.get('launchId')
    launch_id = launch_id if isinstance(launch_id, str) and UUID_RE.fullmatch(launch_id) else None
    root_sid = raw.get('rootSessionId')
    root_sid = root_sid if isinstance(root_sid, str) and UUID_RE.fullmatch(root_sid) else None
    raw_ls_port = raw.get('lsHttpPort')
    ls_http_port = (
        raw_ls_port
        if isinstance(raw_ls_port, int) and not isinstance(raw_ls_port, bool) and 1 <= raw_ls_port <= 65535
        else None
    )
    ann_title, ann_archived = annotation_info(native, gemini_home)
    prompt = clean_user_input(raw.get('lastUserInput'))
    transcript = transcript_path(raw, native, gemini_home)
    last_assistant = _text(raw.get('lastAssistantMessage'), 16000)
    if name == 'Stop' and fully_idle and not error and not last_assistant and transcript:
        from antigravity_sessions import latest_final_answer_step
        reply = latest_final_answer_step(transcript)
        if reply and (step_idx is None or reply[0] >= step_idx):
            last_assistant = reply[1][:16000]
    return {
        'hook_event_name': name,
        'provider': 'antigravity',
        'session_id': sid,
        'native_session_id': native,
        'cwd': cwd,
        'model': clean_model_name(_text(raw.get('modelName'), 150)),
        'prompt': prompt,
        'protocol_prompt': _protocol_user_input(raw.get('lastUserInput')) if name == 'PreInvocation' else None,
        'turn_id': _text(raw.get('turnId'), 100),
        'last_assistant_message': last_assistant,
        'annotation_title': ann_title,
        'annotation_archived': ann_archived,
        'ls_http_port': ls_http_port,
        'raw_last_user_input': _text(raw.get('lastUserInput'), 32000),
        'tool_name': tool_name,
        'tool_input': tool_args,
        'tool_response': tool_response,
        'step_idx': step_idx,
        'invocation_num': invocation_num,
        'execution_num': execution_num,
        'termination_reason': termination,
        'fully_idle': fully_idle,
        'user_canceled': termination.upper() == 'USER_CANCELED',
        'custom_terminated': termination.upper() == 'TERMINAL_CUSTOM_HOOK',
        'error': error,
        'launch_id': launch_id,
        'cli_runner': raw.get('cliRunner') is True,
        'root_session_id': root_sid,
        'isolated_background': is_isolated_or_ephemeral_transcript(raw, native, gemini_home),
        'transcript_path': transcript,
    }
