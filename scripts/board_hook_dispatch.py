"""Observational Hooks and the board's own request-confirmation guard.

Ordinary App prompts are never enrolled into a board confirmation flow. A guard
can only deny tools for the exact host turn already identified as a board preview.
"""
import re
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
    if name == 'UserPromptSubmit':
        pending = confirmation_gate.pending_board_request(sid)
        if (pending and pending.get('phase') == 'restating'
                and event.get('prompt') == confirmation_gate.make_confirmation_prompt(pending['prompt'])):
            confirmation_gate.bind_board_turn(sid, turn_id)
    if name == 'PreToolUse' and confirmation_gate.should_block_tool(sid, turn_id):
        return {'hookSpecificOutput': {'hookEventName': name, 'permissionDecision': 'deny',
            'permissionDecisionReason': '这是看板发起的需求复述轮次；本轮只复述并等待网页确认，不调用工具。'}}
    return None
