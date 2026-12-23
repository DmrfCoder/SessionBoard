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


def append_goal_ledger_context(board, event, root_sid, output):
    """Append the same single-agent goal view for each desktop prompt hook."""
    from tatai.core import goal_anchor, goal_ledger, hook_protocol, teams
    import observed_sessions

    sid = event['session_id']
    provider = event.get('provider') or 'codex'
    source = event.get('source')
    input_kind = event.get('input_kind')
    if (event['hook_event_name'] != 'UserPromptSubmit' or any(event.get(key) for key in (
            'cli_runner', 'cliRunner', 'is_child_continuation', 'injected_prompt', 'async_rewake',
            'board_async_rewake', 'isolated_background', 'ephemeral', 'temporary', 'subagent', 'agent_id',
            'workflow_trigger', 'team_role_id',
    )) or event.get('thread_source') == 'subagent'
            or (isinstance(source, dict) and 'subagent' in source)
            or (isinstance(input_kind, str) and input_kind in hook_protocol.VALID_INPUT_KINDS
                and input_kind not in {'human', 'question_answer'})):
        return output
    if provider == 'codex' and 'transcript_path' in event and not event['transcript_path']:
        return output
    with board.lock:
        if sid in board.excluded_sessions or root_sid in board.excluded_sessions:
            return output
        task = dict(board.sessions.get(root_sid) or {})
    if task.get('is_team_worker') or task.get('team_root_session_id'):
        return output
    raw = event.get('protocol_prompt')
    if not isinstance(raw, str):
        raw = event.get('prompt')
    if (not isinstance(raw, str) or not raw.strip() or task.get('ephemeral') or task.get('temporary')
            or observed_sessions.is_ignored_background_session(task, title=event.get('session_title'), prompt=raw)):
        return output
    if provider == 'codex':
        from tatai.hosts.codex.app import CODEX_SUGGESTION_HEADER
        if raw.strip().splitlines()[0].rstrip() == CODEX_SUGGESTION_HEADER:
            return output

    session_ids = (sid, root_sid, event.get('native_session_id'), event.get('root_session_id'),
                   event.get('team_root_session_id'))
    if any(teams.is_team_session(candidate) or teams.root_for_worker_session(candidate)
           for candidate in dict.fromkeys(sid for sid in session_ids if isinstance(sid, str) and sid)):
        return output
    user_input, _ = hook_protocol.resolve_user_input(board, event, host_root=root_sid, raw_prompt_text=raw)
    prompt = user_input['text']
    if not user_input['is_human'] or not prompt.strip() or goal_anchor._is_automatic_goal(prompt):
        return output

    cwd = event.get('cwd') or task.get('cwd')
    goal_ledger.record_user_message(root_sid, prompt, request_id=user_input['request_id'] or '',
                                    source='hook', trigger_distill='lazy', distill_policy='single_agent', cwd=cwd)
    count = task.get('compaction_count')
    marker = f'{provider}:{count}' if provider in {'claude', 'codex'} and type(count) is int and count > 0 else ''
    tail = goal_ledger.consume_single_agent_injection(
        root_sid, compaction_marker=marker, trigger_on_compaction=True, cwd=cwd,
    )
    if not tail:
        return output
    output = dict(output or {})
    specific = dict(output.get('hookSpecificOutput') or {})
    existing = specific.get('additionalContext')
    specific.update(hookEventName='UserPromptSubmit',
                    additionalContext=f'{existing}\n\n{tail}' if existing else tail)
    output['hookSpecificOutput'] = specific
    return output


def dispatch(event, *, board=None):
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
        output = None
        if not event.get('cli_runner') and child_root is None:
            delta = cli_continuations.consume_unsynced_for_app(sid)
            if not delta:
                try:
                    from tatai.core import teams
                    delta = teams.consume_worker_delta_for_desktop_hook(sid)
                except Exception:
                    delta = None
            if delta:
                output = {'hookSpecificOutput': {
                    'hookEventName': 'UserPromptSubmit',
                    'additionalContext': delta['system_message'],
                }}
            if board is not None and event.get('provider') != 'trae':
                output = append_goal_ledger_context(board, event, root_sid, output)
        return output
    if name == 'PreToolUse' and confirmation_gate.should_block_tool(root_sid, turn_id):
        return {'hookSpecificOutput': {'hookEventName': name, 'permissionDecision': 'deny',
            'permissionDecisionReason': '这是看板发起的需求复述轮次；本轮只复述并等待网页确认，不调用工具。'}}
    return None
