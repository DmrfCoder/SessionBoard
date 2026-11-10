"""Normalize Claude Code Hook events for this board (P1: observation only).

The original Claude desktop App / CLI session keeps execution. This module never
returns a Hook decision yet; follow-up delivery and remote approval arrive in
later phases and will reuse the same normalized event.
"""
from pathlib import Path
import re

import session_hosts

EVENTS = frozenset({'SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse',
                    'PermissionRequest', 'Notification', 'Stop', 'SubagentStop', 'SessionEnd'})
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
    agent_id = _text(raw.get('agent_id'), 100)
    return {
        'hook_event_name': name, 'provider': 'claude', 'session_id': sid,
        'native_session_id': native, 'cwd': cwd,
        'prompt_id': _text(raw.get('prompt_id'), 100),
        'prompt': prompt,
        'injected_prompt': bool(prompt and prompt.lstrip().startswith(INJECTED_PROMPT_PREFIXES)),
        'session_title': _text(raw.get('session_title'), 500),
        'permission_mode': _text(raw.get('permission_mode'), 40),
        'tool_name': _text(raw.get('tool_name'), 200),
        'notification_type': _text(raw.get('notification_type'), 80),
        'stop_hook_active': raw.get('stop_hook_active') is True,
        'last_assistant_message': _text(raw.get('last_assistant_message'), 16000),
        'agent_id': agent_id,
        'subagent': agent_id is not None or name == 'SubagentStop',
        'transcript_path': transcript_path(raw, native),
    }


def dispatch(raw):
    """Return (normalized event, Hook output). P1 never alters the host."""
    return normalize(raw), None
