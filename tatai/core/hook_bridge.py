"""Normalize Tower's hook policy callbacks and translate decisions to each host."""
import os
import re

import cli_continuations
import followup_outbox

from tatai.core import archive_bridge, teams

_EVENTS = frozenset({'SessionStart', 'UserPromptSubmit', 'PreInvocation', 'PreToolUse', 'Stop', 'Interrupt'})
_FIELDS = (
    'cwd', 'prompt', 'tool_name', 'tool_input', 'last_assistant_message',
    'model', 'transcript_path', 'source', 'tool_use_id', 'tool_call_id', 'step_idx',
)
_BLOCKING = {'PreToolUse', 'Stop'}
_FILE_MUTATING_TOOLS = frozenset({
    'applypatch', 'edit', 'editfile', 'multiedit', 'notebookedit', 'write',
    'writefile', 'writetofile', 'createfile', 'savefile', 'deletefile', 'removefile', 'movefile',
    'renamefile', 'copyfile', 'replacefilecontent', 'multireplacefilecontent',
    'replaceinfile', 'strreplace', 'insertfile', 'inserteditintofile',
    'writecode',
})
_SHELL_TOOLS = frozenset({
    'bash', 'shell', 'shellcommand', 'execcommand', 'runcommand', 'terminal',
    'powershell', 'executecommand', 'executebash', 'executepython', 'sendcommandinput',
    'writestdin', 'schedule', 'schedulejob',
})
_READONLY_REASON = '当前为研发工作流只读阶段，禁止使用写入或命令执行工具。'


def _payload(board, event):
    provider = event.get('provider') or 'codex'
    sid = event['session_id']
    host_root = event.get('root_board_sid') or sid
    host_root = (cli_continuations.root_for_child(sid, provider)
                 or cli_continuations.root_for_child(host_root, provider)
                 or (host_root if host_root != sid else event.get('root_session_id'))
                 or sid)
    team_root = (
        teams.root_for_worker_session(sid) or teams.root_for_worker_session(host_root)
        or event.get('team_root_session_id') or host_root
    )
    team = teams.get_team_session(team_root) if teams.is_team_session(team_root) else None
    state = (team or {}).get('state') or {}
    config = (team or {}).get('config') or {}
    workflow_turn = state.get('turn_id')
    workflow_turn = workflow_turn if isinstance(workflow_turn, str) and workflow_turn.startswith('workflow_') else None
    role_id = event.get('team_role_id')
    if workflow_turn and host_root == team_root and config.get('mode') == 'dynamic':
        role_id = state.get('active_role_id') or role_id
    if team and not role_id:
        role_id = next(
            (teams.base_role_id(key) for key, worker in team['workers'].items()
             if worker['worker_session_id'] == host_root), None,
        )
        if team_root == host_root and not role_id:
            role_id = state.get('active_role_id') if state.get('active_worker_sid') == host_root else None
            role_id = role_id or config.get('coordinator_role')
    if role_id:
        role_id = teams.base_role_id(role_id)
    coord_key = config.get('coordinator_role')
    coordinator_ids = {
        role['id'] for role in config.get('roles', [])
        if coord_key and coord_key in {role['id'], role.get('mention')}
    }
    subagent = bool(event.get('subagent'))
    coordinator = bool(
        team and not subagent and (
            role_id in coordinator_ids
            or (host_root == team_root and config.get('mode') == 'pipeline')
        )
    )
    with board.lock:
        task = board.sessions.get(host_root) or {}
        followup = getattr(board, 'followups', {}).get(host_root) or {}
        native_id = event.get('native_session_id') or sid
        turn_id = event.get('turn_id') or event.get('prompt_id') or event.get('invocation_num')
        turn_id = turn_id if turn_id is not None else task.get('turn_id')
        active = followup.get('status') in {'starting', 'running', 'waiting_relay', 'waiting_session', 'needs_approval'}
        workflow_id = state.get('turn_id') if team and state.get('status') == 'running' else (
            followup.get('client_request_id') if active else None
        )
        payload = {name: event.get(name) for name in _FIELDS}
        payload['cwd'] = payload['cwd'] or task.get('cwd')
        payload['model'] = payload['model'] or task.get('model')
        workflow_read_only = (
            followup.get('workflow_read_only')
            and followup.get('status') in {'starting', 'running', 'needs_approval'}
        )
    workflow_read_only = workflow_read_only or event.get('enforce_workflow_read_only') is True
    payload.update(
        provider=provider, hook_event_name=event['hook_event_name'], session_id=sid,
        root_session_id=team_root if team else host_root, native_session_id=native_id,
        subagent=bool(subagent), is_child_continuation=bool(event.get('is_child_continuation')),
        host_session_id=host_root, workflow_read_only=bool(workflow_read_only),
        workflow_request_id=workflow_id if isinstance(workflow_id, str) and workflow_id.startswith('workflow_') else None,
        turn_id=turn_id, is_team_session=bool(team), team_role_id=role_id,
        is_coordinator=coordinator, team_turn_read_only=bool(state.get('turn_read_only')),
    )
    if (workflow_turn and coordinator and state.get('active_role_can_delegate') and
            event.get('hook_event_name') == 'Stop' and isinstance(payload['last_assistant_message'], str)):
        payload['team_handoff'] = bool(teams.parse_delegations(
            payload['last_assistant_message'], teams.active_roles(config)))
    if event.get('stop_hook_active') is True:
        payload['stop_hook_active'] = True
    recovery = event.get('goal_recovery')
    if provider == 'antigravity' and recovery:
        payload['goal_recovery'] = {
            'checkpoint_step': recovery['step'],
            'snapshot_step': recovery['snapshot']['step_index'] if recovery['snapshot'] else None,
            'latest_goal_at': recovery['latest_goal_at'],
        }
    return payload, bool(workflow_read_only), subagent


def _dictionary(value):
    return value if isinstance(value, dict) else {}


def _reason(output):
    specific = _dictionary(output.get('hookSpecificOutput'))
    for value in (specific.get('permissionDecisionReason'), output.get('reason'), output.get('message')):
        if isinstance(value, str) and value.strip():
            return value.strip()[:16000]
    return '研发工作流策略拒绝本次操作。'


def _blocked(output, event_name):
    specific = _dictionary(output.get('hookSpecificOutput'))
    if event_name == 'PreToolUse':
        return any(value in ('deny', 'block') for value in (
            output.get('decision'), output.get('permissionDecision'), specific.get('permissionDecision'),
        ))
    if event_name == 'Stop':
        return output.get('decision') in ('block', 'deny', 'continue')
    return False


def _render_block(provider, event_name, reason):
    if event_name == 'Stop':
        return {'decision': 'continue' if provider == 'antigravity' else 'block', 'reason': reason}
    if provider == 'antigravity':
        return {'decision': 'deny', 'reason': reason}
    return {'hookSpecificOutput': {
        'hookEventName': event_name, 'permissionDecision': 'deny',
        'permissionDecisionReason': reason,
    }}


def mark_board_stop(board, event, stops):
    """Capture the interruption before local Hook bookkeeping consumes its marker."""
    if event['hook_event_name'] != 'Stop' or event.get('subagent') or event.get('fully_idle') is False:
        return
    sid = event.get('root_board_sid') or event['session_id']
    task = board.sessions.get(sid) or {}
    # Antigravity confirms natural completion even when a late stop request is still queued.
    reason = (event.get('termination_reason') or '').upper()
    normal_antigravity_end = event.get('provider') == 'antigravity' and reason in {'STOP', 'SUCCESS', 'NO_TOOL_CALL'}
    marker = sid in stops and not normal_antigravity_end
    already_stopped = task.get('last_event') == 'board_stopped' and task.get('status') != 'running'
    if not (marker or already_stopped or event.get('custom_terminated') or event.get('user_canceled')):
        return
    event['board_stopped'] = True
    followup = board.followups.get(sid) or {}
    request_id = followup.get('client_request_id')
    if request_id and request_id.startswith('workflow_'):
        followup_outbox.sync_from_followup(sid, request_id, status='failed', stopped=True)


def request_policy(board, event, *, require_response=False):
    """Evaluate local read-only enforcement and request a best-effort external policy."""
    name = event['hook_event_name']
    if name not in _EVENTS or any(event.get(key) for key in ('async_rewake', 'isolated_background', 'ephemeral')):
        return {}
    if name == 'Stop':
        if event.get('fully_idle') is False:
            return {}
        if event.get('user_canceled') or event.get('board_stopped'):
            event = dict(event, hook_event_name='Interrupt')
            name = 'Interrupt'
    payload, workflow_read_only, subagent = _payload(board, event)
    tool_name = re.split(r'__|\.', str(payload['tool_name'] or ''))[-1].lower()
    tool = re.sub(r'[^a-z0-9]', '', tool_name)
    timeout = 1.5 if name in _BLOCKING else 1.2
    disabled = os.environ.get('LARKAI_HOOK_BRIDGE_DISABLED', '').strip().lower() in {'1', 'true', 'yes', 'on'}
    response = {}
    if not disabled:
        response = archive_bridge._post_json('/api/hooks/policy', payload, timeout=timeout, disabled=False) or {}
    output = response.get('output', response)
    policy = _dictionary(output)
    specific = _dictionary(policy.get('hookSpecificOutput'))
    context = policy.get('additionalContext') or specific.get('additionalContext')
    policy_available = response.get('ok') is not False and (
        (response.get('ok') is True and 'output' in response and output == {})
        or policy.get('decision') in ('allow', 'deny', 'block', 'continue')
        or policy.get('permissionDecision') in ('allow', 'deny')
        or specific.get('permissionDecision') in ('allow', 'deny')
        or isinstance(context, str)
    )
    result = {}
    if isinstance(context, str) and context.strip():
        result['context'] = context.strip()[:16000]
        step = policy.get('goal_archive_step')
        recovery = payload.get('goal_recovery')
        if response.get('ok') is not False and recovery and type(step) is int and step == recovery['checkpoint_step']:
            result['goal_archive_step'] = step
    if policy.get('continue') is False and (
        name in {'SessionStart', 'UserPromptSubmit', 'PreInvocation'}
        or (name == 'PreToolUse' and payload['provider'] == 'antigravity')
    ):
        result['stop_reason'] = policy.get('stopReason') or '工作流上下文恢复失败'
    if require_response and not policy_available:
        result['block'] = _READONLY_REASON
    elif name == 'PreToolUse' and (payload['team_turn_read_only'] or workflow_read_only) and (
        tool in _FILE_MUTATING_TOOLS or (tool in _SHELL_TOOLS and not policy_available)
    ):
        result['block'] = _READONLY_REASON
    elif _blocked(policy, name) and not (
        name == 'Stop' and (subagent or (payload['is_team_session'] and not payload['is_coordinator']))
    ):
        result['block'] = _reason(policy)
    return result


def merge_output(event, output, policy):
    """Keep Tower's decision and context while applying any additional restriction."""
    name = event['hook_event_name']
    provider = event.get('provider') or 'codex'
    if provider == 'antigravity' and name in {'PreToolUse', 'PostToolUse'}:
        if name == 'PreToolUse' and policy and policy.get('stop_reason'):
            return _render_block(provider, name, policy['stop_reason'])
        if name == 'PreToolUse' and policy and policy.get('block') and not _blocked(output or {}, name):
            return _render_block(provider, name, policy['block'])
        if output is None:
            return None
        return {key: value for key, value in output.items() if key not in {'injectSteps', 'terminationBehavior'}}
    if not policy:
        return output
    merged = dict(output or {})
    if policy.get('block') and not _blocked(merged, name):
        merged = _render_block(provider, name, policy['block'])
    context = policy.get('context')
    if policy.get('stop_reason'):
        if provider == 'antigravity':
            merged.update(terminationBehavior='terminate',
                          injectSteps=[*(merged.get('injectSteps') or []),
                                       {'errorMessage': {'userMessage': policy['stop_reason']}}])
        else:
            merged.update({'continue': False, 'stopReason': policy['stop_reason']})
        return merged
    if context:
        if provider == 'antigravity':
            if name in {'SessionStart', 'PreInvocation', 'UserPromptSubmit'}:
                merged['injectSteps'] = [
                    *(merged.get('injectSteps') or []),
                    {'systemMessage': {'systemMessage': context}},
                ]
        else:
            specific = dict(_dictionary((output or {}).get('hookSpecificOutput')))
            specific.update(_dictionary(merged.get('hookSpecificOutput')))
            current = specific.get('additionalContext')
            specific.update(hookEventName=name, additionalContext='\n\n'.join(
                part for part in (current, context) if isinstance(part, str) and part
            ))
            merged['hookSpecificOutput'] = specific
    return merged



def runner_read_only_denial(board, session_id, provider, native_id, name, tool_input):
    """Decide a native runner's explicit tool approval with the same workflow gate."""
    event = {
        'hook_event_name': 'PreToolUse', 'session_id': session_id, 'provider': provider,
        'native_session_id': native_id, 'tool_name': name, 'tool_input': tool_input,
        'enforce_workflow_read_only': True,
        'is_child_continuation': cli_continuations.root_for_child(native_id, provider) == session_id,
    }
    return request_policy(board, event, require_response=True).get('block')
