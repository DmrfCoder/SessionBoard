"""Normalize Tower's hook policy callbacks and translate decisions to each host."""
from __future__ import annotations

import ast
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from hashlib import sha256
import json
import logging
import os
import re
import shlex
import sqlite3
import sys
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

import cli_continuations
import followup_outbox
import session_hosts

from tatai.core import archive_bridge, hook_protocol, human_inputs, teams
from tatai.core.write_attribution import is_readonly_shell_command

INITIAL_ENTRY_TIMEOUT = 5.0
NEW_TURN_ENTRY_TIMEOUT = 3.5
QUESTION_ANSWERED_TIMEOUT = 4.0
ENTRY_TIMEOUT = 1.2
BLOCKING_TIMEOUT = 1.5
JIT_ENTRY_TIMEOUT = 2.5

_PROMPT_ENTRY_EVENTS = hook_protocol.PROMPT_ENTRY_EVENTS
_QUESTION_ANSWERED = hook_protocol.EVENT_QUESTION_ANSWERED
_V2_FIELDS = frozenset({'protocol_version', 'event_id', 'turn', 'user_input', 'workspace', 'team',
                        'assistant_output', 'question_reply'})
_ENTRY_EVENTS = _PROMPT_ENTRY_EVENTS | {'SessionStart'}
_BLOCKING = frozenset({'PreToolUse', 'Stop'})
_EVENTS = _ENTRY_EVENTS | _BLOCKING | {'PostToolUse', 'Interrupt', _QUESTION_ANSWERED}
_GUARD_LIMIT = 512
_DIAGNOSTIC_LIMIT = 512
_CONTEXT_LIMIT = 16000
_FIELDS = (
    'cwd', 'prompt', 'tool_name', 'tool_input', 'last_assistant_message',
    'model', 'transcript_path', 'source', 'tool_use_id', 'tool_call_id', 'step_idx', 'tool_response',
)
_FILE_MUTATING_TOOLS = frozenset({
    'applypatch', 'edit', 'editfile', 'multiedit', 'notebookedit', 'write',
    'writefile', 'writetofile', 'createfile', 'savefile', 'deletefile', 'removefile', 'movefile',
    'renamefile', 'copyfile', 'replacefilecontent', 'multireplacefilecontent',
    'replaceinfile', 'strreplace', 'insertfile', 'inserteditintofile',
    'writecode',
})
_SHELL_TOOLS = frozenset({
    'bash', 'shell', 'shellcommand', 'exec', 'execcommand', 'runcommand', 'terminal',
    'terminalcommand', 'runterminalcommand', 'runshellcommand',
    'powershell', 'executecommand', 'executebash', 'executepython', 'sendcommandinput',
    'writestdin', 'schedule', 'schedulejob',
})
_READONLY_REASON = '当前为研发工作流只读阶段，禁止使用写入或命令执行工具。'
_WORKER_FILE_REASON = '当前子角色处于只读核查模式，禁止修改、新建或删除文件。'
_WORKER_SHELL_REASON = '当前子角色处于只读核查模式，禁止执行可能修改工作区或系统状态的命令。'
_BROWSER_MCP_SERVERS = {
    'chrome_devtools', 'chrome-devtools', 'playwright', 'puppeteer',
    'claude-in-chrome', 'browser', 'browser-use', 'browser_use',
}
_BROWSER_TOOL_PREFIXES = tuple(
    prefix
    for server in _BROWSER_MCP_SERVERS
    for prefix in (f'{server}/', f'mcp_{server.replace("-", "_")}_', f'mcp__{server}__')
) + ('browser_', 'mcp_browser', 'mcp__browser')
_BROWSER_TOOLS = {'open_browser_url', 'read_browser_page'}
_COMMAND_INPUT_KEYS = ('CommandLine', 'commandLine', 'command', 'cmd', 'script')
_SHELL_TOKEN = re.compile(
    r'''(?P<duplicate>[12]>&[12](?=$|[\s;&|<>]))'''
    r'''|(?P<redirect>[0-9]*(?:>>|>\||<>|>|<)|&>>?)'''
    r'''|(?P<separator>&&|\|\||[;|\n])|(?P<space>[ \t]+)'''
    r'''|(?P<word>(?:'[^']*'|"(?:\\[^\n]|[^"\\$`])*"|\\[^\n]|[^\s'"\\;&|<>(){}$`#*?\[\]])+)'''
    r'''|(?P<unsupported>.)''',
    re.DOTALL,
)
_SHELL_EXECUTABLE_DIRS = {'', '/bin', '/usr/bin', '/sbin', '/usr/sbin', '/opt/homebrew/bin'}
_NON_COMMAND_SHELL_TOOLS = {'sendcommandinput', 'writestdin', 'schedule', 'schedulejob', 'executepython'}
_PYTHON_READ_MODULES = {'collections', 'json', 'pathlib', 're', 'sys'}
_PYTHON_READ_FUNCTIONS = {
    'Counter', 'Path', 'all', 'any', 'bool', 'dict', 'enumerate', 'float', 'int', 'isinstance',
    'len', 'list', 'max', 'min', 'open', 'print', 'range', 'repr', 'reversed', 'set', 'sorted',
    'str', 'sum', 'tuple', 'zip',
}
_PYTHON_READ_METHODS = {
    'compile', 'count', 'dumps', 'endswith', 'exists', 'find', 'findall', 'finditer', 'fullmatch',
    'get', 'glob', 'group', 'groups', 'is_dir', 'is_file', 'items', 'iterdir', 'join', 'keys',
    'load', 'loads', 'lower', 'lstrip', 'match', 'read', 'read_bytes', 'read_text',
    'readline', 'readlines', 'resolve', 'rglob', 'rstrip', 'search', 'split',
    'splitlines', 'startswith', 'stat', 'strip', 'upper', 'values',
}
_PYTHON_READ_ATTRIBUTES = _PYTHON_READ_METHODS | (_PYTHON_READ_FUNCTIONS - {'open'}) | {
    'argv', 'name', 'parent', 'parts', 'stem', 'stdin', 'suffix', 'suffixes',
}


def _readonly_python(script):
    try:
        tree = ast.parse(script)
    except (SyntaxError, ValueError, RecursionError):
        return False
    nodes = list(ast.walk(tree))
    direct_open_calls = {
        id(node.func) for node in nodes if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name) and node.func.id == 'open'
    }
    for node in nodes:
        if isinstance(node, ast.Import) and any(alias.name not in _PYTHON_READ_MODULES for alias in node.names):
            return False
        if isinstance(node, ast.ImportFrom) and (
            node.level or node.module not in _PYTHON_READ_MODULES
            or any(alias.name not in _PYTHON_READ_ATTRIBUTES for alias in node.names)
        ):
            return False
        if isinstance(node, ast.Attribute) and (node.attr not in _PYTHON_READ_ATTRIBUTES or not isinstance(node.ctx, ast.Load)):
            return False
        if isinstance(node, ast.Name) and node.id == 'open' and id(node) not in direct_open_calls:
            return False
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in _PYTHON_READ_FUNCTIONS:
            name = func.id
        elif isinstance(func, ast.Attribute) and func.attr in _PYTHON_READ_METHODS:
            name = func.attr
        else:
            return False
        if any(isinstance(arg, ast.Starred) for arg in node.args) or any(kw.arg is None for kw in node.keywords):
            return False
        if name == 'open':
            modes = node.args[1:2] + [kw.value for kw in node.keywords if kw.arg == 'mode']
            if any(kw.arg == 'opener' for kw in node.keywords) or len(node.args) > 7:
                return False
            if any(not isinstance(mode, ast.Constant) or mode.value not in ('r', 'rt', 'rb') for mode in modes):
                return False
    return True


def _readonly_shell_segment(words, *, cwd=None, redirected=False):
    executable, *args = words
    directory, name = os.path.split(executable)
    from cli_turn_runner import is_read_only_schedule_argv

    if is_read_only_schedule_argv(words, cwd=cwd):
        return not redirected
    if directory not in _SHELL_EXECUTABLE_DIRS:
        return False
    if name == 'cd':
        return len(args) == 1 and not args[0].startswith('-')
    if name == 'jq':
        return True
    if re.fullmatch(r'python(?:3(?:\.\d+)?)?', name):
        if args[:1] == ['-B']:
            args = args[1:]
        return len(args) >= 2 and args[0] == '-c' and _readonly_python(args[1])
    if name == 'curl':
        # Disable curlrc so the command line fully describes the request and output.
        return bool(args and args[0] in {'-q', '--disable'} and any(
            arg.startswith(('http://', 'https://')) for arg in args[1:]
        ) and all(
            arg in {'--fail', '--head', '--silent', '--show-error', '--location'}
            or re.fullmatch(r'-[fsSIL]+', arg) or arg.startswith(('http://', 'https://')) for arg in args[1:]
        ))
    if name in {'less', 'more'}:
        return False  # Interactive pagers can launch commands.
    if name == 'awk' and any(arg.startswith('-') and arg not in {'-', '--'} and not arg.startswith(('-F', '-v')) for arg in args):
        return False
    return is_readonly_shell_command(shlex.join((name, *args)))


def _is_mutating_shell_command(tool_input, *, cwd=None):
    """Fail closed unless each command and redirection can be classified as read-only."""
    command = tool_input
    if isinstance(tool_input, dict):
        command = next((tool_input[key] for key in _COMMAND_INPUT_KEYS if key in tool_input), None)
    if not isinstance(command, str) or not command.strip() or '\0' in command:
        return True

    words = []
    redirect = None
    redirected = False
    found = False
    for token in _SHELL_TOKEN.finditer(command):
        kind, raw = token.lastgroup, token.group()
        if kind == 'space':
            continue
        if kind == 'word':
            word, = shlex.split(raw)
            if redirect is None:
                words.append(word)
            elif not redirect.endswith('<') and word != '/dev/null':
                return True
            redirect = None
        elif redirect is not None or kind == 'unsupported':
            return True
        elif kind == 'redirect':
            redirect = raw
            redirected = True
        elif kind == 'duplicate':
            redirected = True
            if raw not in {'2>&1', '1>&2'}:
                return True
        elif words:
            if not _readonly_shell_segment(words, redirected=redirected):
                return True
            found, words, redirected = True, [], False
        elif raw != '\n':
            return True
    if redirect is not None:
        return True
    return not (_readonly_shell_segment(words, cwd=None if found else cwd or os.getcwd(),
                                         redirected=redirected) if words else found)

_READ_ONLY_ACTION_TOKENS = {'research', 'review', 'plan'}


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
        if _READ_ONLY_ACTION_TOKENS.intersection(teams.role_key_subslot_tokens(key)):
            return True
    spec = next((r for r in config.get('roles', []) if r.get('id') == role_id), None) if role_id else None
    return bool(spec and spec.get('permission_mode') == 'read_only')


def _is_app_final_gate(event, sid, host_root):
    from tatai.core import final_gate
    if event.get('launch_id'):
        return False
    native_ids = (event.get('native_session_id'), sid, host_root)
    return (any(final_gate.is_app_gate_conversation(value) for value in native_ids)
            or ((event.get('provider') or 'codex') == 'antigravity'
                and final_gate.is_app_probe_conversation(
                    *native_ids,
                    prompt=event.get('protocol_prompt') or event.get('prompt') or event.get('raw_last_user_input'),
                    title=event.get('annotation_title') or event.get('session_title') or event.get('title'), remember=True,
                )))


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


_ROOT_NATIVE_PROVIDERS = ('claude', 'antigravity')


def _host_native_session_id(provider, host_root, candidates):
    """The host-side native ID of `host_root`, or None.

    A candidate is accepted only when Tower's own canonical mapping turns it back into `host_root`,
    so an extension never receives a guessed or mismatched ID.
    """
    if provider not in _ROOT_NATIVE_PROVIDERS or not isinstance(host_root, str) or not host_root:
        return None
    for native in candidates:
        if not isinstance(native, str) or not native:
            continue
        try:
            if session_hosts.canonical(provider, native) == host_root:
                return native
        except ValueError:
            continue
    return None


def _root_native_candidates(provider, host_root, *, turn_native, root_task_native, is_root_turn):
    """Where the root's native ID may come from: this turn itself, the board, then the session-hosts table.

    A CLI continuation runs in a child session, so its own native ID is never offered for the root.
    """
    if is_root_turn:
        yield turn_native
    yield root_task_native
    if provider in _ROOT_NATIVE_PROVIDERS:
        try:
            row = session_hosts.owner(host_root)
        except Exception:
            row = None
        if row and row.get('provider') == provider:
            yield row.get('native_session_id')


def _subagent_type(tool_name, tool_input):
    if not isinstance(tool_name, str) or not isinstance(tool_input, dict):
        return ''
    name = re.split(r'__|\.', tool_name.strip().lower())[-1]
    if name not in ('invoke_subagent', 'task', 'agent', 'spawn_agent'):
        return ''
    values = [tool_input.get(key) for key in
              ('TypeName', 'type_name', 'subagent_type', 'agent_type', 'name')]
    normalized = [value.strip().lower() for value in values if isinstance(value, str)]
    if 'browser' in normalized:
        return 'browser'
    if 'self' in normalized:
        return 'self'
    return 'self' if name == 'spawn_agent' else ''


def _is_browser_tool(tool_name, tool_input):
    if not isinstance(tool_name, str):
        return False
    name = tool_name.strip().lower()
    if _subagent_type(tool_name, tool_input) == "browser":
        return True
    if name == 'call_mcp_tool':
        if not isinstance(tool_input, dict):
            return False
        return any(
            isinstance(server, str) and server.strip().lower() in _BROWSER_MCP_SERVERS
            for server in (tool_input.get(key) for key in ('ServerName', 'server_name', 'serverName', 'server'))
        )
    return name in _BROWSER_TOOLS or name.startswith(_BROWSER_TOOL_PREFIXES)


def _workspace_payload(board, event, payload, task_cwd):
    from tatai import paths
    from tatai.web.handlers import worktree

    workspace = {'cwd': task_cwd or payload['cwd'], 'mode': 'direct'}
    store = getattr(board, '__dict__', {}).get('worktree_store')
    if store is None and not (paths.DATA_DIR / 'board-state.sqlite3').is_file():
        return workspace
    ids = (payload['session_id'], payload['host_session_id'], payload['root_session_id'])
    launch_id = event.get('launch_id')
    try:
        record = worktree.bound_worktree(board, *ids, launch_id=launch_id)
        readonly_root = worktree.main_readonly_root(board, *ids, launch_id)
    except (OSError, sqlite3.DatabaseError):
        return workspace
    if record:
        workspace.update({field: record.get(field) for field in ('repo_root', 'worktree_path', 'branch_name', 'managed_by_tower')})
        workspace['mode'] = 'worktree'
    if readonly_root:
        workspace.update(mode='main_readonly', repo_root=readonly_root)
    return workspace


def _turn_payload(board, event, provider, host_root):
    key = (provider, host_root, event['session_id']) if event.get('subagent') else (provider, host_root)
    tracker = hook_protocol.turn_state_tracker(board)
    name = event['hook_event_name']
    raw = event.get('protocol_prompt')
    if not isinstance(raw, str):
        raw = event.get('prompt')
    with board.lock:
        previous = tracker.current_user_input(key)
        intent = None
        if name in _PROMPT_ENTRY_EVENTS and not event.get('_legacy_question_reply'):
            user_input, intent = hook_protocol.resolve_user_input(board, event, host_root=host_root, raw_prompt_text=raw)
            if event.get('entry_policy_degraded') is True and previous is not None:
                user_input = previous
            turn = tracker.observe_prompt(key, provider=provider, event=event, user_input=user_input)
            if previous is not None and turn['phase'] == 'continuation':
                user_input = previous
        elif name == _QUESTION_ANSWERED or event.get('_legacy_question_reply'):
            user_input, _ = hook_protocol.resolve_user_input(board, event, host_root=host_root, raw_prompt_text='')
            turn = tracker.current_turn(key, event=event, phase_override='question_answer')
            turn['is_human_input'] = user_input['is_human']
        else:
            user_input = previous
            if name == 'Interrupt' or (name == 'Stop' and event.get('fully_idle') is not False):
                turn = tracker.close_turn(key, event=event, interrupted=name == 'Interrupt')
            else:
                turn = tracker.current_turn(key, event=event)
    return turn, user_input, intent


def _payload(board, event, provider, host_root):
    sid = event['session_id']
    turn, user_input, intent = _turn_payload(board, event, provider, host_root)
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
        any(teams.has_delegated_subslot(key) for key in (role_key, event.get('team_role_id')))
        or teams.normalize_action_mode(event.get('team_action_mode'))
        or (slot_for_worker and (
            slot_for_worker.get('slot_id')
            or teams.normalize_action_mode(slot_for_worker.get('action_mode'))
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
            or (active_is_coord is True and active_role_id == role_id
                and host_root == state.get('active_worker_sid'))
            or (host_root == team_root and config.get('mode') == 'pipeline')
        )
    )
    explicit_coordinator = event.get('is_coordinator')
    if subagent or is_delegated_subslot:
        coordinator = False
    elif isinstance(explicit_coordinator, bool) and team:
        coordinator = explicit_coordinator
    role_spec = next((role for role in config.get('roles', []) if role['id'] == role_id), None)
    permission = event.get('team_permission_mode')
    if not isinstance(permission, str) or permission not in teams.VALID_PERMISSION_MODES:
        permission_slot = slot_for_worker
        if permission_slot is None and not coordinator and len(active_slots) == 1:
            sole_slot = active_slots[0]
            if isinstance(sole_slot, dict) and role_id and sole_slot.get('role_id') == role_id:
                permission_slot = sole_slot
        permission = (permission_slot or {}).get('permission_mode')
        if not permission and not coordinator and role_spec:
            permission = role_spec.get('permission_mode')
    with board.lock:
        task = board.sessions.get(host_root) or {}
        task_cwd = task.get('cwd')
        followup = getattr(board, 'followups', {}).get(host_root) or {}
        native_id = event.get('native_session_id') or task.get('native_session_id') or sid
        root_task_native = task.get('native_session_id')
        turn_id = event.get('turn_id') or event.get('prompt_id') or event.get('invocation_num')
        turn_id = turn_id if turn_id is not None else task.get('turn_id')
        active = followup.get('status') in {'starting', 'running', 'waiting_relay', 'waiting_session', 'needs_approval'}
        workflow_id = state.get('turn_id') if team and state.get('status') == 'running' else (
            followup.get('client_request_id') if active else None
        )
        payload = {name: event.get(name) for name in _FIELDS}
        payload['cwd'] = payload['cwd'] or task_cwd
        payload['model'] = payload['model'] or task.get('model')
        workflow_read_only = (
            followup.get('workflow_read_only')
            and followup.get('status') in {'starting', 'running', 'needs_approval'}
        )
    if event['hook_event_name'] in _PROMPT_ENTRY_EVENTS:
        prompt = payload['prompt']
        if (intent and user_input['resolution'] == 'registry_request_id'
                and intent['request_id'] == user_input['request_id']
                and hook_protocol.extract_leading_request_id(prompt) != intent['request_id']):
            prompt = intent['delivered_prompt'] or user_input['text']
        if isinstance(prompt, str) and prompt:
            prompt = hook_protocol.strip_hook_worktree_prefixes(prompt)
        payload['prompt'] = prompt
    payload['tool_response'] = (
        hook_protocol.bounded_tool_response(payload['tool_response']) if event['hook_event_name'] == 'PostToolUse' else None
    )
    workflow_read_only = workflow_read_only or any(
        event.get(flag) is True for flag in ('enforce_workflow_read_only', 'workflow_read_only')
    )
    team_turn_read_only = bool(state.get('turn_read_only')) or event.get('team_turn_read_only') is True
    app_final_gate = _is_app_final_gate(event, sid, host_root)
    # A workflow turn can mark its coordinator's slot read-only for the host sandbox.
    # Keep that restriction at turn scope so Shell commands reach the fail-closed policy check.
    workflow_coordinator_only = bool(
        team and coordinator is True and not subagent and not is_delegated_subslot
        and not app_final_gate and workflow_turn and (workflow_read_only or team_turn_read_only)
        and (role_spec or {}).get('permission_mode') != 'read_only'
    )
    host_native_id = _host_native_session_id(provider, host_root, _root_native_candidates(
        provider, host_root, turn_native=native_id, root_task_native=root_task_native,
        is_root_turn=host_root == sid,
    ))
    if host_native_id:
        payload['host_native_session_id'] = host_native_id
    payload.update(
        provider=provider, hook_event_name=event['hook_event_name'], session_id=sid,
        root_session_id=team_root if team else host_root, native_session_id=native_id,
        subagent=bool(subagent), is_child_continuation=bool(event.get('is_child_continuation')),
        host_session_id=host_root, workflow_read_only=bool(workflow_read_only),
        workflow_request_id=workflow_id if isinstance(workflow_id, str) and workflow_id.startswith('workflow_') else None,
        turn_id=turn_id, is_team_session=bool(team), team_role_id=role_id,
        is_coordinator=coordinator,
        team_turn_read_only=team_turn_read_only,
        team_worker_read_only=event.get('team_worker_read_only') is True or (
            not workflow_coordinator_only and permission == 'read_only'
        ),
        team_role_read_only=not workflow_coordinator_only and (
            event.get('team_role_read_only') is True or (
                provider == 'antigravity' and (
                    app_final_gate
                    or (bool(team) and _team_role_read_only(event, config, role_id, role_key, slot_for_worker))
                )
            )
        ),
    )
    operator = teams.active_operator_role(config)
    if operator:
        payload['team_operator_mention'] = operator['mention']
        payload['team_operator_name'] = operator['name']
    if team and subagent:
        payload['archive_mode'] = 'read_only'
    elif team:
        archive_mode = event.get('archive_mode')
        write_modes = ('coordinator_write', 'slot_write')
        if is_delegated_subslot and archive_mode in write_modes:
            archive_mode = 'auto'
        if archive_mode not in teams.VALID_ARCHIVE_MODES or archive_mode == 'auto':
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
    team_payload = None
    if team:
        eff_harness = (event.get('harness') or (slot_for_worker or {}).get('harness')
                       or state.get('active_harness') or (role_spec or {}).get('harness') or 'auto')
        team_payload = dict(
            root_session_id=team_root, mode=config.get('mode'), role_id=role_id,
            role_mention=(role_spec or {}).get('mention'), is_coordinator=coordinator,
            permission_mode=permission or (role_spec or {}).get('permission_mode'),
            archive_mode=payload.get('archive_mode'), turn_read_only=team_turn_read_only,
            harness=teams.archive_policy_harness(provider, eff_harness, archive_mode=payload.get('archive_mode')),
            worker_read_only=payload['team_worker_read_only'], role_read_only=payload['team_role_read_only'],
        )
    if intent and isinstance(intent.get('team_meta'), dict):
        team_payload = dict(intent['team_meta'], **(team_payload or {}))
    assistant = None
    if payload['last_assistant_message'] is not None or payload['tool_response'] is not None:
        assistant = dict(text=payload['last_assistant_message'], tool_response=payload['tool_response'], model=payload['model'])
    payload.update(
        protocol_version=hook_protocol.PROTOCOL_VERSION, event_id=event.get('event_id') or uuid4().hex,
        turn=turn, user_input=user_input, workspace=_workspace_payload(board, event, payload, task_cwd),
        team=team_payload, assistant_output=assistant,
        question_reply=event.get('question_reply') or (intent or {}).get('question_reply'),
    )
    if (event['hook_event_name'] == 'UserPromptSubmit' and provider == 'codex'
            and (user_input or {}).get('kind') == 'question_answer'
            and not event.get('question_reply') and not (intent or {}).get('question_reply')):
        raw = event.get('protocol_prompt')
        if not isinstance(raw, str):
            raw = event.get('prompt')
        payload['question_reply'] = hook_protocol.parse_codex_question_reply_prompt(raw)
    return payload


def _fingerprint(text):
    return sha256(text.encode('utf-8', errors='surrogatepass')).hexdigest()[:16]


@dataclass
class _PolicyGuard:
    entry_degraded: bool = False
    entry_degraded_retryable: bool = False
    jit_entry_attempted: bool = False
    pending_recovery_context: tuple[str, ...] = ()
    initial_prompt_entry_settled: bool = False
    entry_generation: int = 0
    protocol_turn_id: str | None = None
    entry_turn: tuple | None = None
    entry_retry_prompt: str | None = None
    unsettled_entry_prompt: str | None = None
    unsettled_entry_turn: tuple | None = None
    consecutive_stop_blocks: int = 0
    same_reason_stop_blocks: int = 0
    last_stop_reason: str | None = None
    consecutive_pretool_denies: int = 0
    same_reason_pretool_denies: int = 0
    last_pretool_reason: str | None = None
    last_pretool_deny_at: float | None = None
    pretool_fused: bool = False
    stop_blocked_after_tool_deny: bool = False
    had_tool_progress: bool = False
    context_injected_since_block: bool = False
    last_injected_context_fp: str | None = None

    def reset_stop_blocks(self):
        self.consecutive_stop_blocks = 0
        self.same_reason_stop_blocks = 0
        self.last_stop_reason = None
        self.stop_blocked_after_tool_deny = False

    def reset_pretool_denies(self):
        self.consecutive_pretool_denies = 0
        self.same_reason_pretool_denies = 0
        self.last_pretool_reason = None
        self.last_pretool_deny_at = None

    def reset_blocks(self):
        self.reset_stop_blocks()
        self.reset_pretool_denies()

    def tool_progress(self):
        self.reset_blocks()
        self.had_tool_progress = True

    def pretool_block_warning(self, reason, *, tightened, started_at=None):
        reason_key = _fingerprint(' '.join(reason.split()))
        # Parallel tool calls from one model step (e.g. Promise.all in a single exec batch)
        # can arrive concurrently before the model has seen the first denial. Keep denying
        # those overlapping siblings without counting them as a retry streak or tripping the fuse.
        if (
            started_at is not None
            and self.last_pretool_deny_at is not None
            and started_at <= self.last_pretool_deny_at
            and self.last_pretool_reason == reason_key
            and self.consecutive_pretool_denies > 0
        ):
            self.had_tool_progress = False
            self.context_injected_since_block = False
            return None
        self.consecutive_pretool_denies += 1
        if self.last_pretool_reason == reason_key:
            self.same_reason_pretool_denies += 1
        else:
            self.last_pretool_reason = reason_key
            self.same_reason_pretool_denies = 1
        self.last_pretool_deny_at = monotonic()
        self.had_tool_progress = False
        self.context_injected_since_block = False
        same_limit, total_limit = (2, 2) if tightened else (3, 4)
        if self.same_reason_pretool_denies >= same_limit or self.consecutive_pretool_denies >= total_limit:
            self.pretool_fused = True
            return 'released PreToolUse after repeated external blocks without progress'
        return None

    def finish_turn(self):
        self.last_injected_context_fp = None
        self.reset_blocks()
        self.pretool_fused = False
        self.had_tool_progress = False
        self.context_injected_since_block = False
        self.clear_entry_recovery()

    def clear_entry_recovery(self):
        self.entry_generation += 1
        self.entry_degraded_retryable = False
        self.jit_entry_attempted = False
        self.pending_recovery_context = ()
        self.entry_retry_prompt = None

    def start_turn(self):
        self.last_injected_context_fp = None
        self.clear_entry_recovery()
        self.entry_degraded = False
        self.unsettled_entry_prompt = None
        self.unsettled_entry_turn = None
        self.pretool_fused = False
        self.had_tool_progress = False
        self.context_injected_since_block = False
        self.reset_blocks()

    def observe_turn(self, event, turn, prompt, *, prompt_entry):
        host_turn = hook_protocol.host_turn_identity(event)
        if prompt_entry:
            if turn['phase'] != 'recovery' and (
                turn['is_new_user_turn'] or (turn['turn_id'] and turn['turn_id'] != self.protocol_turn_id)
            ):
                self.start_turn()
                self.entry_turn = None
            self.protocol_turn_id = turn['turn_id']
            if isinstance(prompt, str) and prompt.strip():
                self.entry_retry_prompt = prompt
        elif (not turn['turn_id'] and host_turn and self.entry_turn
                and host_turn[0] == self.entry_turn[0] and host_turn != self.entry_turn):
            # A tool hook can be the first observed event after the board starts.
            self.start_turn()
        if host_turn is not None:
            self.entry_turn = host_turn

    def settle_entry(self, context):
        recovered = self.entry_degraded
        self.entry_degraded = False
        self.entry_degraded_retryable = False
        self.entry_retry_prompt = None
        self.unsettled_entry_prompt = None
        self.unsettled_entry_turn = None
        self.initial_prompt_entry_settled = True
        parts = context if isinstance(context, (list, tuple)) else (context,)
        normalized = '\n'.join(' '.join(value.split()) for value in parts
                               if isinstance(value, str) and value.strip())
        fingerprint = _fingerprint(normalized) if normalized else None
        if recovered or (fingerprint and fingerprint != self.last_injected_context_fp):
            self.last_injected_context_fp = fingerprint
            self.context_injected_since_block = bool(fingerprint)
            self.had_tool_progress = False
            self.reset_blocks()
        elif fingerprint:
            self.context_injected_since_block = False

    def stop_block_warning(self, reason, *, tightened):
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
        same_limit, total_limit = (2, 2) if tightened else (3, 4)
        if self.same_reason_stop_blocks >= same_limit or self.consecutive_stop_blocks >= total_limit:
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


def get_policy_diagnostics(board, *, session_id=None, root_session_id=None, clear=False) -> list[dict]:
    """Return matching records; legacy destructive drains consume blocking diagnostics only.

    Preflight observations remain available to read-only diagnostic clients rather
    than being rendered as repeated tool denials by the worker ledger consumer.
    """
    with board.lock:
        records = getattr(board, '_hook_policy_diagnostics', ())
        if not records:
            return []
        matches = []
        retained = deque(maxlen=_DIAGNOSTIC_LIMIT) if clear else None
        for record in records:
            if clear and record.get('kind') == 'entry_preflight_fallback':
                retained.append(record)
                continue
            if (session_id is None or session_id in (record['session_id'], record['host_session_id'])) and (
                root_session_id is None or root_session_id == record['root_session_id']
            ):
                matches.append(dict(record))
            elif retained is not None:
                retained.append(record)
        if retained is not None:
            board._hook_policy_diagnostics = retained
        return matches


def _record_policy_diagnostic(board, extension_id, payload, *, kind, **details):
    # Called while board.lock is held.
    records = getattr(board, '_hook_policy_diagnostics', None)
    if records is None:
        records = board._hook_policy_diagnostics = deque(maxlen=_DIAGNOSTIC_LIMIT)
    records.append({
        **{key: payload[key] for key in (
            'session_id', 'host_session_id', 'root_session_id', 'provider', 'hook_event_name',
        )},
        'extension_id': extension_id,
        'kind': kind,
        **details,
    })


def _record_entry_failure(board, extension_id, payload, transport, *, jit=False):
    if extension_id is None and transport.error_kind in {'disabled', 'missing_token'}:
        return
    kind = 'jit_entry_failure' if jit else 'entry_failure'
    details = {key: getattr(transport, key) for key in (
        'error_kind', 'http_status', 'elapsed_ms', 'retryable', 'detail',
    )}
    _record_policy_diagnostic(board, extension_id, payload, kind=kind, **details)
    fields = ' '.join(f'{key}={value!r}' for key, value in details.items())
    print(
        f'[hook-policy] WARNING: {kind} session_id={payload["session_id"]!r} '
        f'root_session_id={payload["root_session_id"]!r} extension.id={extension_id!r} '
        f'provider={payload["provider"]} hook_event_name={payload["hook_event_name"]} {fields}',
        file=sys.stderr,
    )


def _hook_bridge_disabled():
    return os.environ.get('LARKAI_HOOK_BRIDGE_DISABLED', '').strip().lower() in {'1', 'true', 'yes', 'on'}


def _is_worktree_deploy_session(board, candidates) -> bool:
    """Return True when any candidate ID belongs to an unattended Worktree deploy run."""
    ids = tuple(dict.fromkeys(
        value.strip() for value in candidates if isinstance(value, str) and value.strip()
    ))
    if not ids or board is None or not hasattr(board, 'lock'):
        return False
    from tatai import paths
    from tatai.storage.stores import WorktreeStore
    from tatai.web.handlers import worktree as worktree_handlers

    team_roots = []
    with board.lock:
        launches = vars(board).get('antigravity_launches') if hasattr(board, '__dict__') else None
        if isinstance(launches, dict):
            for launch_id, info in launches.items():
                if not isinstance(info, dict):
                    continue
                known = {
                    launch_id, info.get('session_id'), info.get('worktree_finalized_sid'),
                }
                if info.get('worktree_deploy_source') and any(cid in known for cid in ids):
                    return True
                if launch_id in ids and info.get('team_root_session_id'):
                    team_roots.append(info['team_root_session_id'])
    store = vars(board).get('worktree_store') if hasattr(board, '__dict__') else None
    if not isinstance(store, WorktreeStore) and not (paths.DATA_DIR / 'board-state.sqlite3').is_file():
        return False
    for cid in dict.fromkeys((*ids, *team_roots)):
        if worktree_handlers.deploy_parent_for_session(board, cid):
            return True
    return False


def entry_policy_preflight_reason(board, provider, session_id, *, root_session_id=None) -> str | None:
    """Check whether the worker's prompt-entry policy needs a retry before dispatch."""
    if _hook_bridge_disabled() or _is_worktree_deploy_session(board, (session_id, root_session_id)):
        return None
    extensions = [
        extension for extension in archive_bridge.hook_extensions()
        if extension.handles(_prompt_entry_event(provider))
        and (extension.id is not None or not archive_bridge._is_disabled())
        and archive_bridge._validate_backend_url(extension.backend_url)
        and extension.read_token()
    ]
    key = _session_key({
        'provider': provider, 'session_id': session_id, 'root_board_sid': session_id,
        'team_root_session_id': root_session_id,
    })
    with board.lock:
        guards = getattr(board, '_hook_policy_guard', {})
        for extension in extensions:
            guard = guards.get((key, extension.id))
            if guard is None:
                return 'missing_guard'
            if guard.entry_degraded:
                return 'entry_degraded'
            if not guard.initial_prompt_entry_settled:
                return 'unsettled'
    return None


def needs_entry_policy_preflight(board, provider, session_id, *, root_session_id=None) -> bool:
    return entry_policy_preflight_reason(
        board, provider, session_id, root_session_id=root_session_id,
    ) is not None


def _prompt_entry_event(provider):
    return 'PreInvocation' if provider == 'antigravity' else 'UserPromptSubmit'


def probe_entry_policy(board, *, provider, session_id, root_session_id, role_id, cwd='', prompt='',
                       archive_mode='coordinator_write', is_coordinator=True, model='') -> dict:
    """Retry policy lookup through the worker's normal prompt-entry path."""
    probe_event = {
        'hook_event_name': _prompt_entry_event(provider),
        'provider': provider, 'session_id': session_id, 'root_board_sid': session_id,
        'team_root_session_id': root_session_id, 'team_role_id': role_id,
        'is_coordinator': bool(is_coordinator), 'archive_mode': archive_mode,
        'cwd': cwd, 'prompt': prompt, 'model': model,
    }
    reason = entry_policy_preflight_reason(
        board, provider, session_id, root_session_id=root_session_id,
    ) or 'unsettled'
    with board.lock:
        _record_policy_diagnostic(board, None, {
            'session_id': session_id, 'host_session_id': session_id,
            'root_session_id': root_session_id, 'provider': provider,
            'hook_event_name': probe_event['hook_event_name'],
        }, kind='entry_preflight_fallback', reason=reason)
    print(f'[hook-policy] WARNING: entry_preflight_fallback session_id={session_id!r} '
          f'root_session_id={root_session_id!r} provider={provider} reason={reason}', file=sys.stderr)
    key = _session_key(probe_event)
    with board.lock:
        guards = getattr(board, '_hook_policy_guard', {})
        for (guard_key, _ext_id), guard in guards.items():
            if guard_key != key:
                continue
            if not (guard.entry_degraded or not guard.initial_prompt_entry_settled):
                continue
            if guard.unsettled_entry_prompt:
                probe_event['prompt'] = guard.unsettled_entry_prompt
            if guard.unsettled_entry_turn:
                turn_field, turn_val = guard.unsettled_entry_turn
                probe_event[turn_field] = turn_val
            if guard.entry_degraded:
                probe_event['entry_policy_degraded'] = True
            break
    result = request_policy(board, probe_event)
    with board.lock:
        degraded = any(guard.entry_degraded for (guard_key, _), guard in
                       getattr(board, '_hook_policy_guard', {}).items() if guard_key == key)
    if isinstance(result, dict) and not degraded and not result.get('_question_answered_delivery_failed'):
        _settle_answered_entry_guards(board, probe_event, result.get('context') or (), include_related=False)
    return result


def _settle_answered_entry_guards(board, event, context=(), *, include_related=True):
    """Settle the entry identities owned by this answer, without changing unrelated workers."""
    provider = event.get('provider') or 'codex'
    with board.lock:
        task = dict(board.sessions.get(event['session_id']) or {})
    candidates = {value for value in (
        event['session_id'], event.get('root_board_sid'), event.get('team_root_session_id'),
        task.get('root_board_sid'), task.get('team_root_session_id'),
    ) if isinstance(value, str) and value}
    if not include_related:
        candidates = {event['session_id']}
    keys = {_session_key(dict(event, session_id=sid, root_board_sid=sid)) for sid in candidates}
    keys.add(_session_key(event))
    extensions = [extension for extension in archive_bridge.hook_extensions()
                  if 'hook_policy' in extension.capabilities
                  and extension.handles(_prompt_entry_event(provider))
                  and (extension.id is not None or not archive_bridge._is_disabled())
                  and archive_bridge._validate_backend_url(extension.backend_url) and extension.read_token()]
    active_ids = {extension.id for extension in extensions}
    with board.lock:
        guards = getattr(board, '_hook_policy_guard', {})
        for (guard_key, extension_id), guard in list(guards.items()):
            if (extension_id in active_ids and guard_key[0] == provider
                    and (guard_key in keys or candidates.intersection(guard_key[1:]))):
                guard.settle_entry(context)
        for key in keys:
            for extension in extensions:
                guard = guards.get((key, extension.id))
                if guard is None:
                    guard = _policy_guard(board, (key, extension.id))
                guard.settle_entry(context)


def _legacy_question_prompt(questions, answers):
    replies = []
    for item in questions:
        if not isinstance(item, dict) or item.get('id') not in answers:
            continue
        qid = item['id']
        value = answers[qid]
        replies.append({'questionItemId': qid, 'question': item.get('question') or '',
                        'answer': ', '.join(str(x) for x in value) if isinstance(value, list) else str(value)})
    if not replies:
        return None
    return '<send_user_message_question_reply>\n' + json.dumps(replies, ensure_ascii=False) + '\n</send_user_message_question_reply>'


def notify_question_answered(board, session_id, question_group, cleaned_answers, *, provider=None,
                             delivery_channel, source='board', native_session_id=None, cwd=None,
                             transcript_path=None, is_child_continuation=None, cli_runner=None) -> dict:
    """Synchronously report a structured question receipt through the policy bridge."""
    if _hook_bridge_disabled() or not session_id or not isinstance(question_group, dict) or not isinstance(cleaned_answers, dict):
        return {}
    questions = question_group.get('questions') or []
    answer = hook_protocol.build_question_reply(
        question_group.get('id'), questions, cleaned_answers, delivery_channel, source=source,
    )
    if not answer['answers']:
        return {}
    with board.lock:
        task = dict(board.sessions.get(session_id) or {})
    provider = provider or task.get('provider') or 'codex'
    question_id = answer['question_id']
    host_turn_id = question_group.get('turn_id')
    tracker = hook_protocol.desktop_question_tracker(board)
    receipt_key = (provider, session_id)
    dedupe_id = (host_turn_id, question_id)
    content_fp = hook_protocol.question_reply_content_fingerprint(questions, cleaned_answers, turn_id=host_turn_id)
    dedupe_ids = [dedupe_id, ('content', content_fp) if content_fp else None]
    identity = [provider, session_id, host_turn_id, question_id, answer['canonical_key']]
    event = {
        'hook_event_name': _QUESTION_ANSWERED,
        'event_id': hook_protocol.prompt_fingerprint(json.dumps(identity)) if question_id else uuid4().hex,
        'provider': provider,
        'session_id': session_id,
        'root_board_sid': task.get('root_board_sid') or session_id,
        'team_root_session_id': task.get('team_root_session_id'),
        'native_session_id': native_session_id if native_session_id is not None else (task.get('native_session_id') or session_id),
        'source': source,
        'input_kind': 'question_answer',
        'question_reply': answer,
        'cwd': cwd if cwd is not None else task.get('cwd'),
        'transcript_path': transcript_path if transcript_path is not None else (task.get('transcript_path') or task.get('path')),
        'is_child_continuation': is_child_continuation if is_child_continuation is not None else task.get('is_child_continuation', False),
        'cli_runner': cli_runner if cli_runner is not None else task.get('cli_runner', False),
        'turn_id': host_turn_id,
    }
    extensions = archive_bridge.hook_extensions()
    result = {}
    if any(extension.supports_question_answered() for extension in extensions):
        try:
            result = request_policy(board, event)
        except Exception as exc:
            print(f'[hook-policy] WARNING: QuestionAnswered notification failed '
                  f'session_id={session_id!r} provider={provider} error={type(exc).__name__}', file=sys.stderr)
            result = {'_question_answered_delivery_failed': True}
    if provider == 'codex' and delivery_channel == 'app_server_sync' and any(
        extension.handles('UserPromptSubmit') and not extension.supports_question_answered() for extension in extensions
    ):
        prompt = _legacy_question_prompt(questions, cleaned_answers)
        if prompt:
            try:
                legacy_result = request_policy(board, dict(
                    event, hook_event_name='UserPromptSubmit', prompt=prompt, _legacy_question_reply=True,
                ))
                if not (legacy_result or {}).get('_question_answered_delivery_failed'):
                    tracker.mark_reported_all(receipt_key, dedupe_ids)
                    _settle_answered_entry_guards(board, event, (legacy_result or {}).get('context') or ())
                return legacy_result or result
            except Exception as exc:
                print(f'[hook-policy] WARNING: legacy question notification failed '
                      f'session_id={session_id!r} provider={provider} error={type(exc).__name__}', file=sys.stderr)
    if not result.get('_question_answered_delivery_failed'):
        tracker.mark_reported_all(receipt_key, dedupe_ids)
        _settle_answered_entry_guards(board, event, result.get('context') or ())
    return result


def notify_codex_sync_question_answer(board, session_id, question_group, cleaned_answers, *, source='board') -> dict:
    """Compatibility entry point for synchronous Codex answers."""
    if not isinstance(question_group, dict) or question_group.get('kind') == 'async':
        return {}
    return notify_question_answered(board, session_id, question_group, cleaned_answers,
                                    provider='codex', delivery_channel='app_server_sync', source=source)


def answer_codex_bridge_question(board, session_id, bridge, payload, *, source='board', receipt_answers=None):
    """Observe both the blocking tool reply and asynchronous steer of an App Server question."""
    fn = bridge.answer_question
    try:
        import inspect
        accepts_cb = 'before_sync_reply' in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        accepts_cb = False
    read_pending = getattr(bridge, 'pending_questions', None)
    group = None
    if callable(read_pending) and isinstance(payload, dict):
        try:
            group = next((g for g in read_pending() if g.get('id') == payload.get('question_id')), None)
        except Exception:
            pass  # The bridge still owns validation and settlement.
    result = fn(payload, before_sync_reply=lambda question, answers: notify_codex_sync_question_answer(
        board, session_id, question, answers if receipt_answers is None else receipt_answers, source=source,
    )) if accepts_cb else fn(payload)
    if group and isinstance(result, dict) and result.get('ok') is True:
        channel = 'app_server_async' if group.get('kind') == 'async' else 'codex_app_native' if not accepts_cb else None
        if channel:
            answers = payload.get('answers') if receipt_answers is None else receipt_answers
            notify_question_answered(board, session_id, group, answers, provider='codex', delivery_channel=channel, source=source)
    return result


def _dictionary(value):
    return value if isinstance(value, dict) else {}


def _ordered_text(values):
    return list(dict.fromkeys(value.strip() for value in values if isinstance(value, str) and value.strip()))


def _explicit_reasons(output, *, legacy=False):
    specific = _dictionary(output.get('hookSpecificOutput'))
    if legacy:
        return _ordered_text((specific.get('permissionDecisionReason'), output.get('reason'), output.get('message'),
                              output.get('permissionDecisionReason'), output.get('stopReason')))[:1]
    return _ordered_text((output.get('reason'), output.get('permissionDecisionReason'),
                          specific.get('permissionDecisionReason'), output.get('stopReason'),
                          output.get('message')))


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
    if event_name in _ENTRY_EVENTS:
        if provider == 'antigravity':
            return {'terminationBehavior': 'terminate',
                    'injectSteps': [{'errorMessage': {'userMessage': reason}}]}
        return {'continue': False, 'stopReason': reason}
    if event_name == 'PostToolUse':
        return {'decision': 'block', 'reason': reason}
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


def _request_extension(extension, payload):
    if extension.protocol_version < hook_protocol.PROTOCOL_VERSION and payload.get('hook_event_name') != _QUESTION_ANSWERED:
        payload = {key: value for key, value in payload.items() if key not in _V2_FIELDS}
    timeout = payload['client_timeout_ms'] / 1000
    start = monotonic()
    options = {'disabled': False, 'extension': extension}
    result = archive_bridge.post_json_result(extension.policy_path, payload, timeout=timeout, **options)
    remaining = start + timeout - monotonic()
    if (not result.retryable or result.error_kind not in {'http_status', 'connection_reset', 'connection_error'}
            or remaining < 0.35):
        return result
    sleep(min(0.08, remaining * 0.2))
    remaining = start + timeout - monotonic()
    milliseconds = int(remaining * 1000)
    if milliseconds <= 0:
        return result
    result = archive_bridge.post_json_result(
        extension.policy_path, dict(payload, client_timeout_ms=milliseconds), timeout=remaining, **options,
    )
    return replace(result, elapsed_ms=int((monotonic() - start) * 1000))


def _transport_result(response):
    if isinstance(response, archive_bridge.TransportResult):
        return response
    if isinstance(response, dict):
        return archive_bridge.TransportResult(data=response)
    return archive_bridge.TransportResult(error_kind='unavailable', detail='No policy response')


@dataclass
class _ExtensionResult:
    contexts: list[str]
    goal_archive_step: int | None
    reasons: list[str]
    stop_reason: str | None = None
    warning: str | None = None
    reason_summary: str = ''
    consecutive_denials: int = 0
    fused: bool = False
    available: bool = False


def _extension_result(response, payload, guard, *, legacy, enforce, local_block, fail_closed, started_at=None):
    name = payload['hook_event_name']
    response = _dictionary(response)
    output = response.get('output', response)
    policy = _dictionary(output)
    specific = _dictionary(policy.get('hookSpecificOutput'))
    context, nested = policy.get('additionalContext'), specific.get('additionalContext')
    contexts = _ordered_text((context or nested,) if legacy else (context, nested))
    decision = policy.get('decision')
    permission = policy.get('permissionDecision')
    nested_permission = specific.get('permissionDecision')
    halt = policy.get('continue') is False
    legacy_halt = legacy and halt and (
        name in _ENTRY_EVENTS or (name == 'PreToolUse' and payload['provider'] == 'antigravity')
    )
    available = response.get('ok') is not False and (
        (response.get('ok') is True and 'output' in response and output == {})
        or decision in ('allow', 'deny', 'block', 'continue')
        or permission in ('allow', 'deny', 'block') or nested_permission in ('allow', 'deny', 'block')
        or isinstance(context or nested, str) or (legacy_halt and (name in _ENTRY_EVENTS or not enforce))
        or (not legacy and (bool(contexts) or halt))
    )
    gate_mode = next((value for value in (policy.get('gate_mode'), specific.get('gate_mode'), response.get('gate_mode'))
                      if value is not None), 'default')
    recovery = payload.get('goal_recovery')
    step = policy.get('goal_archive_step')
    receipt = (step if contexts and response.get('ok') is not False and recovery
               and type(step) is int and step == recovery['checkpoint_step'] else None)

    stop_reason = None
    if legacy_halt:
        stop_reason = next(iter(_ordered_text((policy.get('stopReason'),))), '工作流上下文恢复失败')
    if legacy:
        denied = _blocked(policy, name)
    else:
        denied = (decision in ('deny', 'block') or permission in ('deny', 'block') or nested_permission in ('deny', 'block')
                  or halt or (name == 'Stop' and decision == 'continue'))
    if name == 'Stop' and (payload['subagent'] or (payload['is_team_session'] and not payload['is_coordinator'])):
        denied = False
    reasons = [_READONLY_REASON] if fail_closed and not available else []
    explicit_stop = _ordered_text((policy.get('stopReason'),)) if stop_reason else []
    explicit_reasons = _explicit_reasons(policy, legacy=legacy) if denied else []
    if not enforce and gate_mode == 'advisory':
        if name in _ENTRY_EVENTS and not contexts:
            contexts = _ordered_text((*contexts, *explicit_reasons, *explicit_stop))
        denied, stop_reason = False, None
    if legacy and (reasons or local_block):
        return _ExtensionResult(contexts, receipt, reasons or [local_block], stop_reason, available=available)
    warning = None
    reason_summary = ''
    consecutive_denials = 0
    fused = False
    if denied or (name == 'PreToolUse' and stop_reason):
        external_reasons = explicit_reasons or ([stop_reason] if stop_reason else [
            '研发工作流策略拒绝本次操作。' if legacy else '扩展策略拒绝本次操作。',
        ])
        reason = '\n\n'.join(external_reasons)[:_CONTEXT_LIMIT]
        reason_summary = ' '.join(reason.split())[:240]
        if not enforce:
            tightened = guard.entry_degraded and gate_mode != 'self_contained'
            if guard.entry_degraded and name in _BLOCKING and not (available and (explicit_reasons or explicit_stop)):
                warning = 'suppressed unactionable external block after entry policy failure'
            elif name == 'PreToolUse':
                if guard.pretool_fused:
                    return _ExtensionResult(contexts, receipt, reasons, available=available)
                warning = guard.pretool_block_warning(reason, tightened=tightened, started_at=started_at)
                consecutive_denials = guard.consecutive_pretool_denies
                fused = bool(warning)
            elif name == 'Stop':
                warning = guard.stop_block_warning(reason, tightened=tightened)
                consecutive_denials = guard.consecutive_stop_blocks
                fused = bool(warning)
        if warning:
            stop_reason = None
        elif denied:
            reasons.extend(external_reasons)
    elif name == 'Stop' and available and not reasons:
        guard.reset_stop_blocks()
    elif name == 'PreToolUse' and available and not enforce:
        guard.reset_pretool_denies()
    return _ExtensionResult(contexts, receipt, reasons, stop_reason, warning,
                            reason_summary, consecutive_denials, fused, available)


def _merge_policy_results(results, local_block, fail_closed):
    contexts, reasons, stop_reasons = [], [], []
    for reply in results:
        contexts.extend(reply.contexts)
        reasons.extend(reply.reasons)
        stop_reasons.append(reply.stop_reason)
    if local_block:
        reasons.insert(0, local_block)
    if fail_closed and not results:
        reasons.append(_READONLY_REASON)
    result = {}
    if contexts:
        parts = _ordered_text(contexts)
        result['context'] = '\n\n'.join(parts)[:_CONTEXT_LIMIT]
        retained = set()
        length = 0
        for part in parts:
            length += len(part)
            if length > _CONTEXT_LIMIT:
                break
            retained.add(part)
            length += 2
        # A checkpoint receipt only counts if the extension's context survived clipping.
        for reply in results:
            if reply.goal_archive_step is not None and retained.issuperset(reply.contexts):
                result['goal_archive_step'] = reply.goal_archive_step
                break
    if reasons:
        result['block'] = '\n\n'.join(_ordered_text(reasons))[:_CONTEXT_LIMIT]
    if stop_reasons := _ordered_text(stop_reasons):
        result['stop_reason'] = '\n\n'.join(stop_reasons)[:_CONTEXT_LIMIT]
    return result


def _entry_failure(transport):
    if transport.error_kind:
        return transport
    return replace(transport, error_kind='invalid_response', detail='Unrecognized policy response', retryable=False)


def _recover_entry(board, extension, request, guard, generation):
    transport = _transport_result(_request_extension(extension, request))
    with board.lock:
        reply = _extension_result(transport.data, request, guard, legacy=extension.id is None,
                                  enforce=False, local_block=None, fail_closed=False)
        if not reply.available:
            _record_entry_failure(board, extension.id, request, _entry_failure(transport), jit=True)
        elif guard.entry_generation == generation and guard.entry_degraded:
            guard.settle_entry(reply.contexts)
            if request['provider'] == 'antigravity':
                guard.pending_recovery_context = tuple(reply.contexts)
            else:
                return reply.contexts
    return []


def _recovery_turn(payload):
    is_human = bool((payload['user_input'] or {}).get('is_human'))
    return dict(payload['turn'], phase='recovery', is_new_user_turn=is_human, is_human_input=is_human)


@dataclass(frozen=True)
class _EntryContextSnapshot:
    contexts: tuple[str, ...]
    turn_id: str | None
    fetched_at: float


def _entry_context_cache(board):
    # All access, including refresh deduplication, is protected by board.lock.
    if not hasattr(board, '_hook_entry_contexts'):
        board._hook_entry_contexts = OrderedDict()
        board._hook_entry_refreshes = set()
    return board._hook_entry_contexts


def _entry_context_turn(payload):
    return payload.get('team_turn_id') or payload['turn'].get('turn_id')


def _cache_entry_context(board, cache_key, payload, contexts):
    cache = _entry_context_cache(board)
    cache[cache_key] = _EntryContextSnapshot(tuple(contexts), _entry_context_turn(payload), monotonic())
    cache.move_to_end(cache_key)
    while len(cache) > _GUARD_LIMIT:
        cache.popitem(last=False)


def _refresh_entry_context(board, extension, payload, guard, generation, snapshot, timeout):
    cache_key = (payload['root_session_id'], extension.id)
    with board.lock:
        _entry_context_cache(board)
        if cache_key in board._hook_entry_refreshes:
            return
        board._hook_entry_refreshes.add(cache_key)

    def refresh():
        try:
            request = dict(payload, client_timeout_ms=int(round(timeout * 1000)))
            transport = _transport_result(_request_extension(extension, request))
            # Use a disposable guard: an advisory refresh must never mutate live policy state.
            reply = _extension_result(transport.data, payload, _PolicyGuard(), legacy=extension.id is None,
                                      enforce=False, local_block=None, fail_closed=False)
            with board.lock:
                if (reply.available and not reply.reasons and not reply.stop_reason
                        and guard.entry_generation == generation
                        and _entry_context_cache(board).get(cache_key) is snapshot):
                    _cache_entry_context(board, cache_key, payload, reply.contexts)
        except Exception:
            pass  # Background refresh is best effort; no degraded state or foreground errors.
        finally:
            with board.lock:
                board._hook_entry_refreshes.discard(cache_key)

    try:
        Thread(target=refresh, name='hook-entry-refresh', daemon=True).start()
    except Exception:
        with board.lock:
            board._hook_entry_refreshes.discard(cache_key)


def request_policy(board, event, *, require_response=False):
    """Apply local read-only rules and evaluate the subscribed extension policies."""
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
    # Classify before extension discovery, payload side effects, or human-input accounting.
    if _is_app_final_gate(event, event['session_id'], key[1]):
        if name != 'PreToolUse':
            return {}
        tool_name = event.get('tool_name') or ''
        tool_input = event.get('tool_input')
        tool = re.sub(r'[^a-z0-9]', '', re.split(r'__|\.', str(tool_name))[-1].lower())
        if (tool in _FILE_MUTATING_TOOLS
                or _is_browser_tool(tool_name, tool_input)
                or _subagent_type(tool_name, tool_input)
                or tool in ('invokesubagent', 'task', 'agent')
                or (tool in _SHELL_TOOLS and (
                    tool in _NON_COMMAND_SHELL_TOOLS
                    or _is_mutating_shell_command(tool_input, cwd=event.get('cwd'))))):
            return {'block': _WORKER_SHELL_REASON if tool in _SHELL_TOOLS else _WORKER_FILE_REASON,
                    'enforced': True}
        return {}
    disabled = _hook_bridge_disabled()
    extensions = [extension for extension in archive_bridge.hook_extensions()
                  if 'hook_policy' in extension.capabilities] if not disabled else []
    if event.get('_legacy_question_reply'):
        extensions = [extension for extension in extensions if not extension.supports_question_answered()]
    payload = _payload(board, event, *key[:2])
    if name == 'PostToolUse':
        with board.lock:
            for extension in extensions:
                _policy_guard(board, (key, extension.id)).tool_progress()
        # Only registered extensions subscribed to this event need an HTTP request.
        if not any(extension.id is not None and extension.handles(name) for extension in extensions):
            return {}
    is_deploy = _is_worktree_deploy_session(
        board,
        (
            payload['session_id'],
            payload['host_session_id'],
            payload['root_session_id'],
            payload.get('native_session_id'),
            event.get('launch_id'),
        ),
    )
    if is_deploy:
        payload['archive_mode'] = 'skip_context'
        if payload['team'] is not None:
            payload['team']['archive_mode'] = 'skip_context'
    read_only = payload['workflow_read_only'] or payload['team_turn_read_only']
    worker_read_only = payload['team_worker_read_only'] or payload['team_role_read_only']
    enforce = require_response or read_only or worker_read_only or event.get('enforce') is True
    tool_name = re.split(r'__|\.', str(payload['tool_name'] or ''))[-1].lower()
    tool = re.sub(r'[^a-z0-9]', '', tool_name)
    local_block = None
    operator_mention = payload.get('team_operator_mention')
    browser_block = (
        name == 'PreToolUse' and payload['is_team_session']
        and payload['team_role_id'] not in teams._OPERATOR_ROLE_IDS and operator_mention
        and _is_browser_tool(payload['tool_name'], payload['tool_input'])
    )
    if browser_block:
        local_block = (
            '编队主控禁止直接调用浏览器工具。请优先使用结构化派单工具 tower_dispatch_tasks 委派浏览器任务，或使用 '
            f'<tower-delegate to="{operator_mention}">浏览器操作任务</tower-delegate>'
            f' 委派给 @{operator_mention}。'
        )
    elif (name == 'PreToolUse' and payload['is_team_session']
          and tool == 'spawnagent'):
        local_block = '原生子代理尚未通过只读、隔离与用量验收，当前保持关闭；请使用同轮并发只读工具或 Tower 编队派单。'
    elif name == 'PreToolUse' and read_only and (
        tool in _FILE_MUTATING_TOOLS
        or _subagent_type(payload['tool_name'], payload['tool_input']) in ('self', 'browser')
    ):
        local_block = _READONLY_REASON
    elif name == 'PreToolUse' and worker_read_only:
        if _subagent_type(payload['tool_name'], payload['tool_input']) in ('self', 'browser'):
            local_block = _WORKER_FILE_REASON
        elif tool in _FILE_MUTATING_TOOLS:
            local_block = _WORKER_FILE_REASON
        elif tool in _SHELL_TOOLS and (
            tool in _NON_COMMAND_SHELL_TOOLS or _is_mutating_shell_command(payload['tool_input'], cwd=payload['cwd'])
        ):
            local_block = _WORKER_SHELL_REASON
    fail_closed = require_response or (name == 'PreToolUse' and read_only and tool in _SHELL_TOOLS)
    enforce = bool(enforce or local_block or fail_closed)
    # This routing decision is local and must reach the host even if an extension is slow or denies for another reason.
    if browser_block:
        return {'block': local_block, 'enforced': enforce}
    prompt_entry = name in _PROMPT_ENTRY_EVENTS and not event.get('_legacy_question_reply')
    # Keep the normalizer pure: only the verified native new-turn entry writes evidence.
    user_input = payload['user_input']
    turn = payload['turn']
    if (prompt_entry and not is_deploy and not event.get('subagent')
            and not payload.get('team_worker') and not payload.get('is_team_worker')
            and not payload.get('is_team_session') and not payload.get('workflow_request_id')
            and not payload.get('workflow_read_only')
            and turn.get('is_new_user_turn') is True
            and (user_input.get('resolution') == 'host_native' and (event.get('source') in {'desktop_native', 'host_native', 'desktop', 'app', 'user_explicit', 'terminal'}
                 or (event.get('provider') and not event.get('cli_runner') and not event.get('board_driven_turn'))))
            and user_input.get('kind') == 'human' and user_input.get('source') == 'desktop_native'
            and isinstance(user_input.get('text'), str) and user_input['text'].strip()):
        try:
            ledger = human_inputs.board_human_inputs(board)
            if ledger is not None:
                turn_id = turn.get('turn_id')
                ledger.record(session_id=payload['session_id'], source='desktop_native',
                              principal=f"desktop_native:{payload['provider']}", text=user_input['text'],
                              turn_id=turn_id, dedupe_key=f'native:{turn_id}' if turn_id else None)
        except Exception:
            logging.getLogger(__name__).exception('Could not record native human input')
    # App conversations can bind asynchronously after the create HTTP response.
    try:
        with board.lock:
            launches = vars(board).get('antigravity_launches') or {}
            initial_inputs = [(info.get('human_input_classification'), info.get('prompt'))
                              for info in launches.values() if isinstance(info, dict)
                              and info.get('session_id') == payload['session_id']]
        for classification, text in initial_inputs:
            if (classification is not None and classification.provenance_verified is True
                    and isinstance(text, str) and text.strip()):
                ledger = human_inputs.board_human_inputs(board)
                if ledger is not None:
                    sid = payload['session_id']
                    ledger.record(session_id=sid, source=classification.source, principal=classification.principal,
                                  text=text, dedupe_key=f'thread:{sid}')
    except Exception:
        logging.getLogger(__name__).exception('Could not record bound App initial input')
    jit_event = _prompt_entry_event(payload['provider'])
    archive_worker = (payload['is_team_session'] and not payload['is_coordinator']
                      and payload.get('archive_mode') == 'read_only')
    allow_jit = (name == 'PreToolUse' and not enforce and not local_block and not is_deploy
                 and not archive_worker)
    calls = []
    turn_guards = []
    with board.lock:
        for extension in extensions:
            subscribed = not is_deploy and extension.handles(name)
            can_recover = allow_jit and extension.handles(jit_event)
            if not subscribed and not can_recover and name not in _BLOCKING and name != 'Interrupt':
                continue
            guard = _policy_guard(board, (key, extension.id))
            if prompt_entry or name == 'PreToolUse':
                guard.observe_turn(event, payload['turn'], payload['prompt'], prompt_entry=prompt_entry)
            cached = None
            hot_coordinator = False
            if prompt_entry and subscribed and not require_response and not is_deploy:
                snapshot = _entry_context_cache(board).get((payload['root_session_id'], extension.id))
                hot_coordinator = bool(
                    payload['is_team_session'] and payload['is_coordinator']
                    and not payload['turn'].get('is_new_user_turn') and payload['turn']['phase'] != 'recovery'
                    and guard.initial_prompt_entry_settled and snapshot is not None
                    and snapshot.turn_id == _entry_context_turn(payload)
                )
                if snapshot is not None and (archive_worker or hot_coordinator):
                    cached = snapshot
                    guard.settle_entry(snapshot.contexts)
                    guard.jit_entry_attempted = True
            timeout = BLOCKING_TIMEOUT if name in _BLOCKING else ENTRY_TIMEOUT
            if name == _QUESTION_ANSWERED:
                timeout = QUESTION_ANSWERED_TIMEOUT
            elif prompt_entry:
                turn = payload['turn']
                if not guard.initial_prompt_entry_settled or guard.entry_degraded or turn['phase'] == 'recovery':
                    timeout = INITIAL_ENTRY_TIMEOUT
                elif turn['is_new_user_turn']:
                    timeout = NEW_TURN_ENTRY_TIMEOUT
            jit_request = None
            if can_recover and guard.entry_degraded and guard.entry_degraded_retryable and not guard.jit_entry_attempted:
                guard.jit_entry_attempted = True
                jit_request = dict(
                    payload, hook_event_name=jit_event, entry_policy_degraded=True,
                    prompt=guard.entry_retry_prompt or payload['prompt'], tool_name=None, tool_input=None,
                    last_assistant_message=None, tool_use_id=None, tool_call_id=None, step_idx=None,
                    tool_response=None, assistant_output=None,
                    event_id=uuid4().hex, turn=_recovery_turn(payload),
                    client_timeout_ms=int(round(JIT_ENTRY_TIMEOUT * 1000)),
                )
            if subscribed or jit_request is not None:
                calls.append((extension, guard, guard.entry_generation, timeout, subscribed, jit_request,
                              cached, hot_coordinator))
            turn_guards.append((guard, guard.entry_generation))

    request_started_at = monotonic()

    def evaluate(call):
        extension, guard, generation, timeout, subscribed, jit_request, cached, hot_coordinator = call
        if cached is not None:
            if hot_coordinator:
                _refresh_entry_context(board, extension, payload, guard, generation, cached, timeout)
            return [], _ExtensionResult(list(cached.contexts), None, [], available=True)
        recovered = _recover_entry(board, extension, jit_request, guard, generation) if jit_request else []
        if not subscribed:
            return recovered, _ExtensionResult([], None, [])
        request = dict(payload, client_timeout_ms=int(round(timeout * 1000)))
        with board.lock:
            if enforce:
                request['enforce'] = True
            elif (
                event.get('entry_policy_degraded') is True
                or (
                    (name in _BLOCKING or name == 'PreInvocation') and guard.entry_degraded
                    and guard.entry_generation == generation
                )
            ):
                request['entry_policy_degraded'] = True
                if prompt_entry:
                    request['turn'] = _recovery_turn(payload)
        transport = _transport_result(_request_extension(extension, request))
        with board.lock:
            same_turn = guard.entry_generation == generation
            reply = _extension_result(
                transport.data, payload, guard if same_turn else _PolicyGuard(),
                legacy=extension.id is None, enforce=enforce,
                local_block=local_block, fail_closed=fail_closed,
                started_at=request_started_at,
            )
            failure = _entry_failure(transport) if name in (_ENTRY_EVENTS | {_QUESTION_ANSWERED}) and not reply.available else None
            if failure:
                _record_entry_failure(board, extension.id, payload, failure)
            if prompt_entry and same_turn:
                recovered = list(guard.pending_recovery_context)
                guard.pending_recovery_context = ()
                if reply.available:
                    guard.settle_entry(recovered or reply.contexts)
                    if (payload['is_team_session'] and payload['is_coordinator']
                            and not is_deploy and not reply.reasons and not reply.stop_reason):
                        _cache_entry_context(board, (payload['root_session_id'], extension.id), payload, reply.contexts)
                elif failure and not require_response:
                    guard.entry_degraded = True
                    guard.entry_degraded_retryable = failure.retryable
                    retry_prompt = payload.get('prompt') or guard.entry_retry_prompt
                    if isinstance(retry_prompt, str) and retry_prompt.strip():
                        guard.unsettled_entry_prompt = retry_prompt
                    if guard.entry_turn is not None:
                        guard.unsettled_entry_turn = guard.entry_turn
            if reply.consecutive_denials >= 2 or reply.fused:
                _record_policy_diagnostic(
                    board, extension.id, payload, kind='consecutive_block', reason=reply.reason_summary,
                    consecutive_denials=reply.consecutive_denials, fused=reply.fused,
                )
            # Keep checkpoint receipts tied to the actual policy reply context.
            return recovered, reply

    if len(calls) > 1:
        with ThreadPoolExecutor(max_workers=min(8, len(calls))) as executor:
            evaluated = list(executor.map(evaluate, calls))
    else:
        evaluated = [evaluate(call) for call in calls]

    results = []
    guard_progress_ok = {}
    for call, (recovered, reply) in zip(calls, evaluated):
        if recovered:
            results.append(_ExtensionResult(recovered, None, []))
        results.append(reply)
        guard_obj = call[1]
        subscribed = call[4]
        if name == 'PreToolUse' and subscribed and not reply.available:
            guard_progress_ok[id(guard_obj)] = False
        if reply.warning:
            print(
                f'[hook-policy] WARNING: {reply.warning} session_id={payload["session_id"]!r} '
                f'root_session_id={payload["root_session_id"]!r} extension.id={call[0].id!r} '
                f'provider={payload["provider"]} hook_event_name={name} reason={reply.reason_summary!r}',
                file=sys.stderr,
            )
    with board.lock:
        # The legacy result already applies its established local-rule precedence.
        result = _merge_policy_results(results, None if calls and calls[0][0].id is None else local_block,
                                       fail_closed)
        blocked = result.get('block') or result.get('stop_reason')
        if blocked:
            result['enforced'] = enforce
        for guard, generation in turn_guards:
            if guard.entry_generation != generation:
                continue
            if name == 'PreToolUse' and not blocked and guard_progress_ok.get(id(guard), True):
                guard.tool_progress()
            elif name in {'Stop', 'Interrupt'} and (name == 'Interrupt' or not blocked):
                guard.finish_turn()
    if (name == _QUESTION_ANSWERED or event.get('_legacy_question_reply')) and any(
            not reply.available for _, reply in evaluated):
        result['_question_answered_delivery_failed'] = True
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
        excluded = {'injectSteps', 'terminationBehavior'}
        if (name != 'PreToolUse' or output.get('decision') not in {'allow', 'auto_approve'}
                or _blocked(output, name) or output.get('continue') is False):
            excluded.add('overwrite')
        return {key: value for key, value in output.items() if key not in excluded}
    if not policy:
        return output
    merged = dict(output or {})
    if policy.get('block') and not _blocked(merged, name):
        restriction = _render_block(provider, name, policy['block'])
        if name in _ENTRY_EVENTS:
            if provider == 'antigravity':
                restriction['injectSteps'] = [*(merged.get('injectSteps') or []), *restriction['injectSteps']]
            merged.update(restriction)
        else:
            merged = restriction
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
    policy = request_policy(board, event, require_response=True)
    return policy.get('block') or policy.get('stop_reason')
