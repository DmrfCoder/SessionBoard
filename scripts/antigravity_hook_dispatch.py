"""Normalize Google Antigravity Hook events for this board.

The original Antigravity App / IDE / CLI session keeps execution. Decisions
(follow-up delivery via Stop, standby, remote approval/answers, stop) are made
by the server from this normalized event; see server.Handler.antigravity_decide.
"""
import json
from pathlib import Path
import re

import cli_continuations
from observed_sessions import clean_model_name
import session_hosts

EVENTS = frozenset({'SessionStart', 'PreInvocation', 'PostInvocation', 'PreToolUse', 'PostToolUse', 'Stop'})
UUID_RE = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')
APP_DIRS = ('antigravity', 'antigravity-ide', 'antigravity-cli')
USER_REQUEST_RE = re.compile(r'<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>', re.DOTALL)
STRIP_TAGS_RE = re.compile(r'<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>', re.DOTALL)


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


def allowed_brain_roots(gemini_home=None):
    base = Path(gemini_home) if gemini_home else (Path.home() / '.gemini')
    roots = []
    for name in APP_DIRS:
        candidate = base / name / 'brain'
        try:
            roots.append(candidate.resolve())
        except OSError:
            roots.append(candidate)
    return roots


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
    if tool_name == 'ask_question' and isinstance(tool_args, dict) and isinstance(tool_args.get('questions'), str):
        try:
            parsed_questions = json.loads(tool_args['questions'])
        except ValueError:
            parsed_questions = None
        if isinstance(parsed_questions, list):
            tool_args = dict(tool_args, questions=parsed_questions)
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
    prompt = clean_user_input(raw.get('lastUserInput'))
    return {
        'hook_event_name': name,
        'provider': 'antigravity',
        'session_id': sid,
        'native_session_id': native,
        'cwd': cwd,
        'model': clean_model_name(_text(raw.get('modelName'), 150)),
        'prompt': prompt,
        'raw_last_user_input': _text(raw.get('lastUserInput'), 32000),
        'tool_name': tool_name,
        'tool_input': tool_args,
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
        'replayed': raw.get('replayed') is True,
        'root_session_id': root_sid,
        'transcript_path': transcript_path(raw, native, gemini_home),
    }
