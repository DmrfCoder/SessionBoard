"""Normalize Tower's hook policy callbacks and translate decisions to each host."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
import os
import re
import sys

import cli_continuations
import followup_outbox

from tatai.core import archive_bridge, teams

INITIAL_ENTRY_TIMEOUT = 5.0
ENTRY_TIMEOUT = 1.2
BLOCKING_TIMEOUT = 1.5

_PROMPT_ENTRY_EVENTS = frozenset({'UserPromptSubmit', 'PreInvocation'})
_ENTRY_EVENTS = _PROMPT_ENTRY_EVENTS | {'SessionStart'}
_BLOCKING = frozenset({'PreToolUse', 'Stop'})
_EVENTS = _ENTRY_EVENTS | _BLOCKING | {'PostToolUse', 'Interrupt'}
_GUARD_LIMIT = 512
_FIELDS = (
    'cwd', 'prompt', 'tool_name', 'tool_input', 'last_assistant_message',
    'model', 'transcript_path', 'source', 'tool_use_id', 'tool_call_id', 'step_idx',
)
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
_ROLE_READONLY_REASON = '当前编队角色为只读（调研/规划/审查）：禁止写入文件，命令仅放行只读查询与测试（git diff/status/log、ls、cat、rg、grep 等）。'
_READ_ONLY_ACTION_SUFFIXES = ('#research', '#review', '#plan')


def _team_role_read_only(event, config, role_id, role_key, slot):
    """Whether the acting team role is read-only, so host hooks enforce it rather than prompts alone.

    Covers cold start (launch record flag), routed read-only modes (binding suffix / active slot) and roles
    configured read-only in the team.
    """
    if event.get('team_role_read_only') is True:
        return True
    if isinstance(slot, dict) and slot.get('read_only'):
        return True
    for key in (role_key, event.get('team_role_id')):
        if isinstance(key, str) and key.endswith(_READ_ONLY_ACTION_SUFFIXES):
            return True
    spec = next((r for r in config.get('roles', []) if r.get('id') == role_id), None) if role_id else None
    return bool(spec and spec.get('permission_mode') == 'read_only')


def _is_app_final_gate(event, sid, host_root):
    from tatai.core import final_gate
    return any(final_gate.is_app_gate_conversation(value)
               for value in (event.get('native_session_id'), sid, host_root))


def _read_only_shell_input(tool_input):
    if not isinstance(tool_input, dict):
        return False
    command = next((tool_input[k] for k in ('command', 'CommandLine', 'commandLine', 'cmd')
                    if isinstance(tool_input.get(k), str)), None)
    if not command:
        return False
    from cli_turn_runner import is_read_only_shell_command
    return is_read_only_shell_command(command)


def _session_key(event):
    provider = event.get('provider') or 'codex'
    sid = event['session_id']
    host_root = event.get('root_board_sid') or sid
    host_root = (cli_continuations.root_for_child(sid, provider)
                 or cli_continuations.root_for_child(host_root, provider)
                 or (host_root if host_root != sid else event.get('root_session_id'))
                 or sid)
    key = (provider, host_root)
    return (*key, sid) if event.get('subagent') else key


def _payload(board, event, provider, host_root):
    sid = event['session_id']
    team_root = (
        teams.root_for_worker_session(sid) or teams.root_for_worker_session(host_root)
        or event.get('team_root_session_id') or host_root
    )
    team = teams.get_team_session(team_root) if teams.is_team_session(team_root) else None
    state = (team or {}).get('state') or {}
    config = (team or {}).get('config') or {}
    workflow_turn = state.get('turn_id')
    workflow_turn = workflow_turn if isinstance(workflow_turn, str) and workflow_turn.startswith('workflow_') else None
    entry_id = teams.entry_role_id(config) if team and config else None
    active_slots = state.get('active_roles') or []
    slot_for_worker = next(
        (slot for slot in active_slots if isinstance(slot, dict) and slot.get('worker_sid') == host_root),
        None,
    )
    matched_worker_key = None
    role_id = event.get('team_role_id')
    if workflow_turn and host_root == team_root and config.get('mode') == 'dynamic':
        role_id = state.get('active_role_id') or role_id
    if team and not role_id:
        if team_root == host_root and state.get('active_worker_sid') == host_root and state.get('active_role_id'):
            role_id = state.get('active_role_id')
        if not role_id:
            matched_worker_key = next(
                (key for key, worker in team['workers'].items()
                 if worker['worker_session_id'] == host_root), None,
            )
            role_id = teams.base_role_id(matched_worker_key) if matched_worker_key else None
        if not role_id and slot_for_worker:
            role_id = slot_for_worker.get('role_id')
        if team_root == host_root and not role_id:
            role_id = (config.get('coordinator_role') if workflow_turn else entry_id) or config.get('coordinator_role')
    role_key = matched_worker_key or role_id
    if role_id:
        role_id = teams.base_role_id(role_id)
    coord_key = config.get('coordinator_role')
    coordinator_ids = {
        role['id'] for role in config.get('roles', [])
        if coord_key and coord_key in {role['id'], role.get('mention')}
    }
    subagent = bool(event.get('subagent'))
    active_is_coord = state.get('active_role_is_coordinator')
    active_role_id = teams.base_role_id(state.get('active_role_id')) if state.get('active_role_id') else None
    is_delegated_subslot = bool(
        (isinstance(role_key, str) and '#' in role_key)
        or (slot_for_worker and (
            slot_for_worker.get('slot_id')
            or teams.normalize_action_mode(slot_for_worker.get('action_mode')) in {'review', 'plan', 'research', 'code', 'ops'}
        ))
    )
    entry_acting_as_coordinator = bool(
        entry_id
        and role_id == entry_id
        and event.get('is_coordinator') is not False
        and not is_delegated_subslot
        and (
            (active_role_id == entry_id and active_is_coord is not False)
            or (active_role_id is None and state.get('status') != 'running')
            or (active_is_coord is True and host_root == state.get('active_worker_sid'))
        )
    )
    coordinator = bool(
        team and (
            role_id in coordinator_ids
            or entry_acting_as_coordinator
            or (host_root == team_root and config.get('mode') == 'pipeline')
        )
    )
    explicit_coordinator = event.get('is_coordinator')
    if subagent or is_delegated_subslot:
        coordinator = False
    elif isinstance(explicit_coordinator, bool) and team:
        coordinator = explicit_coordinator
    with board.lock:
        task = board.sessions.get(host_root) or {}
        followup = getattr(board, 'followups', {}).get(host_root) or {}
        native_id = event.get('native_session_id') or task.get('native_session_id') or sid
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
        team_role_read_only=provider == 'antigravity' and (
            _is_app_final_gate(event, sid, host_root)
            or (bool(team) and _team_role_read_only(event, config, role_id, role_key, slot_for_worker))
        ),
    )
    if team and subagent:
        payload['archive_mode'] = 'read_only'
    elif team:
        archive_mode = event.get('archive_mode')
        write_modes = ('coordinator_write', 'slot_write')
        if is_delegated_subslot and archive_mode in write_modes:
            archive_mode = 'auto'
        if archive_mode not in teams.VALID_ARCHIVE_MODES or archive_mode == 'auto':
            role_spec = next((role for role in config.get('roles', []) if role['id'] == role_id), None)
            if is_delegated_subslot and role_spec:
                configured_mode = str(role_spec.get('archive_mode') or '').strip().lower()
                if configured_mode in write_modes:
                    role_spec = {**role_spec, 'archive_mode': 'auto'}
            archive_mode = teams.resolve_role_archive_mode(
                config, role_spec, is_coordinator=coordinator,
                is_root_worker=host_root == team_root and not is_delegated_subslot,
            )
        payload['archive_mode'] = archive_mode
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
    return payload


def _fingerprint(text):
    return sha256(text.encode('utf-8', errors='surrogatepass')).hexdigest()[:16]


@dataclass
class _PolicyGuard:
    entry_degraded: bool = False
    initial_prompt_entry_settled: bool = False
    awaiting_new_turn_after_stop: bool = False
    entry_turn: tuple | None = None
    entry_prompt: str | None = None
    consecutive_stop_blocks: int = 0
    same_reason_stop_blocks: int = 0
    last_stop_reason: str | None = None
    consecutive_pretool_denies: int = 0
    stop_blocked_after_tool_deny: bool = False
    had_tool_progress: bool = False
    context_injected_since_block: bool = False

    def reset_blocks(self):
        self.consecutive_stop_blocks = 0
        self.same_reason_stop_blocks = 0
        self.last_stop_reason = None
        self.consecutive_pretool_denies = 0
        self.stop_blocked_after_tool_deny = False

    def tool_progress(self):
        self.reset_blocks()
        self.had_tool_progress = True

    def tool_denied(self):
        self.consecutive_pretool_denies += 1
        self.had_tool_progress = False
        self.context_injected_since_block = False

    def finish_turn(self):
        self.reset_blocks()
        self.had_tool_progress = False
        self.context_injected_since_block = False
        self.awaiting_new_turn_after_stop = True

    def update_entry(self, event, available, disabled, require_response, context):
        name = event['hook_event_name']
        if not available:
            if disabled or require_response:
                return
            self.entry_degraded = True
            self.awaiting_new_turn_after_stop = False
        if name == 'SessionStart':
            if available:
                self.entry_degraded = False
            return
        if available and name in _PROMPT_ENTRY_EVENTS:
            self.initial_prompt_entry_settled = True

        # Antigravity can emit several invocations for one user turn.
        turn = next(((field, event[field]) for field in ('turn_id', 'prompt_id', 'execution_num', 'invocation_num')
                     if event.get(field) is not None), None)
        prompt = event.get('prompt')
        prompt = _fingerprint(prompt.strip()) if isinstance(prompt, str) and prompt.strip() else None
        new_input = ((turn is not None and turn != self.entry_turn)
                     or (prompt is not None and prompt != self.entry_prompt))
        if turn is not None:
            self.entry_turn = turn
        if prompt is not None:
            self.entry_prompt = prompt
        new_turn = (new_input or self.awaiting_new_turn_after_stop) if name == 'UserPromptSubmit' else (
            new_input and self.awaiting_new_turn_after_stop
        )
        if available and (context or new_turn):
            self.entry_degraded = False
            self.awaiting_new_turn_after_stop = False
            self.context_injected_since_block = bool(context)
            self.had_tool_progress = False
            self.reset_blocks()

    def stop_block_warning(self, reason):
        fingerprint = _fingerprint(' '.join(reason.split()))
        self.consecutive_stop_blocks += 1
        if fingerprint == self.last_stop_reason:
            self.same_reason_stop_blocks += 1
        else:
            self.last_stop_reason = fingerprint
            self.same_reason_stop_blocks = 1
        if self.consecutive_pretool_denies and not self.had_tool_progress and not self.context_injected_since_block:
            if self.stop_blocked_after_tool_deny:
                return 'released Stop after repeated tool/Stop denial'
            self.stop_blocked_after_tool_deny = True
        if self.same_reason_stop_blocks > 2 or self.consecutive_stop_blocks > 3:
            return 'released Stop after repeated external blocks without progress'
        return None


def _policy_guard(board, key):
    # The caller holds board.lock. Keep the HTTP round trip outside that lock.
    guards = getattr(board, '_hook_policy_guard', None)
    if guards is None:
        guards = board._hook_policy_guard = OrderedDict()
    guard = guards.get(key)
    if guard is None:
        guard = guards[key] = _PolicyGuard()
        if len(guards) > _GUARD_LIMIT:
            guards.popitem(last=False)
    else:
        guards.move_to_end(key)
    return guard


def _hook_bridge_disabled():
    return os.environ.get('LARKAI_HOOK_BRIDGE_DISABLED', '').strip().lower() in {'1', 'true', 'yes', 'on'}


def needs_entry_policy_preflight(board, provider, session_id, *, root_session_id=None) -> bool:
    """Check whether the worker's prompt-entry policy needs a retry before dispatch."""
    if _hook_bridge_disabled() or archive_bridge._is_disabled() or not archive_bridge._read_token():
        return False
    key = _session_key({
        'provider': provider, 'session_id': session_id, 'root_board_sid': session_id,
        'team_root_session_id': root_session_id,
    })
    with board.lock:
        guards = getattr(board, '_hook_policy_guard', None)
        guard = guards.get(key) if guards is not None else None
        return guard is None or guard.entry_degraded or not guard.initial_prompt_entry_settled


def probe_entry_policy(board, *, provider, session_id, root_session_id, role_id, cwd='', prompt='',
                       archive_mode='coordinator_write', is_coordinator=True, model='') -> dict:
    """Retry policy lookup through the worker's normal prompt-entry path."""
    return request_policy(board, {
        'hook_event_name': 'PreInvocation' if provider == 'antigravity' else 'UserPromptSubmit',
        'provider': provider, 'session_id': session_id, 'root_board_sid': session_id,
        'team_root_session_id': root_session_id, 'team_role_id': role_id,
        'is_coordinator': bool(is_coordinator), 'archive_mode': archive_mode,
        'cwd': cwd, 'prompt': prompt, 'model': model,
    })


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
    key = _session_key(event)
    if name == 'PostToolUse':
        with board.lock:
            _policy_guard(board, key).tool_progress()
        return {}
    payload = _payload(board, event, *key[:2])
    role_read_only = payload.get('team_role_read_only') and not (
        payload['workflow_read_only'] or payload['team_turn_read_only']
    )
    read_only = payload['workflow_read_only'] or payload['team_turn_read_only'] or bool(role_read_only)
    enforce_policy = require_response or read_only
    tool_name = re.split(r'__|\.', str(payload['tool_name'] or ''))[-1].lower()
    tool = re.sub(r'[^a-z0-9]', '', tool_name)
    timeout = BLOCKING_TIMEOUT if name in _BLOCKING else ENTRY_TIMEOUT
    disabled = _hook_bridge_disabled()
    with board.lock:
        guard = _policy_guard(board, key)
        if name in _PROMPT_ENTRY_EVENTS and (not guard.initial_prompt_entry_settled or guard.entry_degraded):
            timeout = INITIAL_ENTRY_TIMEOUT
        if not enforce_policy and (name in _BLOCKING or name == 'PreInvocation') and guard.entry_degraded:
            payload['entry_policy_degraded'] = True
    payload['client_timeout_ms'] = int(round(timeout * 1000))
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
        name in _ENTRY_EVENTS
        or (name == 'PreToolUse' and payload['provider'] == 'antigravity')
    ):
        result['stop_reason'] = policy.get('stopReason') or '工作流上下文恢复失败'
    warning = None
    with board.lock:
        guard = _policy_guard(board, key)
        if name in _ENTRY_EVENTS:
            guard.update_entry(event, policy_available, disabled, require_response, result.get('context'))
        if require_response and not policy_available:
            result['block'] = _READONLY_REASON
        elif name == 'PreToolUse' and role_read_only and (
            tool in _FILE_MUTATING_TOOLS
            or (tool in _SHELL_TOOLS and not _read_only_shell_input(payload.get('tool_input')))
        ):
            result['block'] = _ROLE_READONLY_REASON
        elif name == 'PreToolUse' and read_only and not role_read_only and (
            tool in _FILE_MUTATING_TOOLS or (tool in _SHELL_TOOLS and not policy_available)
        ):
            result['block'] = _READONLY_REASON
        elif _blocked(policy, name) and not (
            name == 'Stop' and (payload['subagent'] or (payload['is_team_session'] and not payload['is_coordinator']))
        ):
            if guard.entry_degraded and not enforce_policy:
                result.pop('stop_reason', None)
                warning = 'suppressed external block after entry policy failure'
            else:
                result['block'] = _reason(policy)
                if name == 'Stop' and not enforce_policy:
                    warning = guard.stop_block_warning(result['block'])
                    if warning:
                        result.pop('block')

        if name == 'PreToolUse':
            if not (result.get('block') or result.get('stop_reason')):
                guard.tool_progress()
            elif not enforce_policy:
                guard.tool_denied()
        elif name in {'Stop', 'Interrupt'} and not result.get('block'):
            guard.finish_turn()
    if warning:
        print(f'[hook-policy] WARNING: {warning} ({payload["provider"]} {name})', file=sys.stderr)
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
