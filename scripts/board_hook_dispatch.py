"""Observational Hooks, return-to-App CLI context sync, and request-confirmation guard.

Ordinary App prompts are never enrolled into a board confirmation flow. A guard
can only deny tools for the exact host turn already identified as a board preview.
When a root Codex App session submits a new prompt after forked board CLI turns,
`UserPromptSubmit` injects the one-time CLI delta via `additionalContext`.
"""
import re

import cli_continuations
import confirmation_gate

EVENTS = frozenset({'SessionStart', 'UserPromptSubmit', 'PreToolUse', 'Stop', 'Interrupt'})
SESSION_RE = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$')


def dispatch(event):
    if not isinstance(event, dict) or event.get('hook_event_name') not in EVENTS:
        raise ValueError('unknown board hook event')
    sid = event.get('session_id')
    if not isinstance(sid, str) or not SESSION_RE.fullmatch(sid):
        raise ValueError('invalid session id')
    name, turn_id = event['hook_event_name'], event.get('turn_id')
    child_root = cli_continuations.root_for_child(sid, 'codex')
    root_sid = event.get('root_session_id') or child_root or sid
    if name == 'UserPromptSubmit':
        pending = confirmation_gate.pending_board_request(root_sid)
        if (pending and pending.get('phase') == 'restating'
                and event.get('prompt') == confirmation_gate.make_confirmation_prompt(pending['prompt'])):
            confirmation_gate.bind_board_turn(root_sid, turn_id)
            return None
        if not event.get('cli_runner') and child_root is None:
            delta = cli_continuations.consume_unsynced_for_app(sid)
            if not delta:
                try:
                    from tatai.core import teams
                    delta = teams.consume_worker_delta_for_desktop_hook(sid)
                except Exception:
                    delta = None
            if delta:
                return {'hookSpecificOutput': {
                    'hookEventName': 'UserPromptSubmit',
                    'additionalContext': delta['system_message'],
                }}
    if name == 'PreToolUse' and confirmation_gate.should_block_tool(root_sid, turn_id):
        return {'hookSpecificOutput': {'hookEventName': name, 'permissionDecision': 'deny',
            'permissionDecisionReason': '这是看板发起的需求复述轮次；本轮只复述并等待网页确认，不调用工具。'}}
    return None
