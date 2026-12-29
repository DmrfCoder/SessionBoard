"""Normalize Claude Code Hook events for this board.

The original Claude desktop App / CLI session keeps execution. Decisions
(follow-up delivery, standby, remote approval/answers) are made by the server
from this normalized event; see server.Handler.claude_decide.
"""
import json
from pathlib import Path
import re

import session_hosts
from tatai.core.hook_protocol import bounded_tool_response
from tatai.core.runner_identity import hook_runner_metadata

EVENTS = frozenset({'SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse',
                    'PermissionRequest', 'Notification', 'Stop', 'StopFailure', 'SubagentStop',
                    'SessionEnd'})
REWAKE_EVENTS = frozenset({'Stop', 'StopFailure', 'SessionStart'})
UUID_RE = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')
PROJECTS_DIR = Path.home() / '.claude' / 'projects'
# Prompts the host injects on its own; they are not the person's words.
INJECTED_PROMPT_PREFIXES = ('<task-notification>', '<local-command', '<command-name>', '<system-reminder>')


def _text(value, limit):
    return value[:limit] if isinstance(value, str) else None


def transcript_path(raw, native_id):
    """Accept only the host's own transcript file for this exact session."""
    value = raw.get('transcript_path')
    if not isinstance(value, str):
        return None
    path = Path(value)
    try:
        resolved = path.resolve()
        root = PROJECTS_DIR.resolve()
    except OSError:
        return None
    if resolved.name != native_id + '.jsonl' or root not in resolved.parents:
        return None
    return str(resolved)


def normalize(raw):
    if not isinstance(raw, dict):
        raise ValueError('Claude Hook 输入必须是对象')
    name = raw.get('hook_event_name')
    if name not in EVENTS:
        raise ValueError('不支持的 Claude Hook')
    native = raw.get('session_id')
    if not isinstance(native, str) or not UUID_RE.fullmatch(native):
        raise ValueError('无效的 Claude 会话 ID')
    cwd = raw.get('cwd') if isinstance(raw.get('cwd'), str) and raw['cwd'].startswith('/') else None
    sid = session_hosts.register('claude', native, cwd)
    prompt = _text(raw.get('prompt'), 16000)
    tool_input = raw.get('tool_input') if isinstance(raw.get('tool_input'), dict) else None
    if tool_input is not None and len(json.dumps(tool_input, ensure_ascii=False)) > 256 * 1024:
        tool_input = None  # oversized inputs are observed but never echoed back to the host
    agent_id = _text(raw.get('agent_id'), 100)
    error = None
    if name == 'StopFailure':  # the turn ended on an API error instead of a normal Stop
        parts = [_text(raw.get(key), 500) for key in ('last_assistant_message', 'error_details', 'error')]
        error = next((part.strip() for part in parts if part and part.strip()), None) or 'API 错误'
    root_sid = raw.get('rootSessionId')
    root_sid = root_sid if isinstance(root_sid, str) and UUID_RE.fullmatch(root_sid) else None
    return {
        'hook_event_name': name, 'provider': 'claude', 'session_id': sid,
        'native_session_id': native, 'cwd': cwd,
        'prompt_id': _text(raw.get('prompt_id'), 100),
        'turn_id': _text(raw.get('turn_id'), 100),
        'model': _text(raw.get('model'), 150),
        'prompt': prompt,
        'protocol_prompt': raw.get('prompt') if name == 'UserPromptSubmit' and isinstance(raw.get('prompt'), str) else None,
        'injected_prompt': bool(prompt and prompt.lstrip().startswith(INJECTED_PROMPT_PREFIXES)),
        'session_title': _text(raw.get('session_title'), 500),
        'permission_mode': _text(raw.get('permission_mode'), 40),
        'tool_name': _text(raw.get('tool_name'), 200),
        'tool_use_id': _text(raw.get('tool_use_id'), 200),
        'tool_input': tool_input,
        'tool_response': bounded_tool_response(raw.get('tool_response')) if name == 'PostToolUse' else None,
        'notification_type': _text(raw.get('notification_type'), 80),
        'stop_hook_active': raw.get('stop_hook_active') is True,
        'async_rewake': raw.get('board_async_rewake') is True and name in REWAKE_EVENTS,
        'error': error,
        'last_assistant_message': _text(raw.get('last_assistant_message'), 16000),
        'agent_id': agent_id,
        'agent_type': _text(raw.get('agent_type'), 100),
        'subagent': agent_id is not None or name == 'SubagentStop',
        'cli_runner': raw.get('cliRunner') is True,
        **hook_runner_metadata(raw),
        'root_session_id': root_sid,
        'entrypoint': _text(raw.get('entrypoint'), 80),
        'transcript_path': transcript_path(raw, native),
    }
