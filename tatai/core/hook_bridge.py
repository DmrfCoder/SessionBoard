"""Normalize Tower's hook policy callbacks and translate decisions to each host."""
from __future__ import annotations

import ast
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
import os
import re
import shlex
import sys

import cli_continuations
import followup_outbox
import session_hosts

from tatai.core import archive_bridge, teams
from tatai.core.write_attribution import is_readonly_shell_command

INITIAL_ENTRY_TIMEOUT = 5.0
ENTRY_TIMEOUT = 1.2
BLOCKING_TIMEOUT = 1.5

_PROMPT_ENTRY_EVENTS = frozenset({'UserPromptSubmit', 'PreInvocation'})
_ENTRY_EVENTS = _PROMPT_ENTRY_EVENTS | {'SessionStart'}
_BLOCKING = frozenset({'PreToolUse', 'Stop'})
_EVENTS = _ENTRY_EVENTS | _BLOCKING | {'PostToolUse', 'Interrupt'}
_GUARD_LIMIT = 512
_DIAGNOSTIC_LIMIT = 512
_CONTEXT_LIMIT = 16000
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


def _readonly_shell_segment(words):
    executable, *args = words
    directory, name = os.path.split(executable)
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


def _is_mutating_shell_command(tool_input):
    """Fail closed unless each command and redirection can be classified as read-only."""
    command = tool_input
    if isinstance(tool_input, dict):
        command = next((tool_input[key] for key in _COMMAND_INPUT_KEYS if key in tool_input), None)
    if not isinstance(command, str) or not command.strip() or '\0' in command:
        return True

    words = []
    redirect = None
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
        elif kind == 'duplicate':
            if raw not in {'2>&1', '1>&2'}:
                return True
        elif words:
            if not _readonly_shell_segment(words):
                return True
            found, words = True, []
        elif raw != '\n':
            return True
    if redirect is not None:
        return True
    return not (_readonly_shell_segment(words) if words else found)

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


def _is_browser_tool(tool_name, tool_input):
    if not isinstance(tool_name, str):
        return False
    name = tool_name.strip().lower()
    if name == 'call_mcp_tool':
        if not isinstance(tool_input, dict):
            return False
        return any(
            isinstance(server, str) and server.strip().lower() in _BROWSER_MCP_SERVERS
            for server in (tool_input.get(key) for key in ('ServerName', 'server_name', 'serverName', 'server'))
        )
    return name in _BROWSER_TOOLS or name.startswith(_BROWSER_TOOL_PREFIXES)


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
        any(isinstance(key, str) and '#' in key for key in (role_key, event.get('team_role_id')))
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
        payload['cwd'] = payload['cwd'] or task.get('cwd')
        payload['model'] = payload['model'] or task.get('model')
        workflow_read_only = (
            followup.get('workflow_read_only')
            and followup.get('status') in {'starting', 'running', 'needs_approval'}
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
    same_reason_pretool_denies: int = 0
    last_pretool_reason: str | None = None
    pretool_fused: bool = False
    pretool_turn: str | int | None = None
    stop_blocked_after_tool_deny: bool = False
    had_tool_progress: bool = False
    context_injected_since_block: bool = False

    def reset_stop_blocks(self):
        self.consecutive_stop_blocks = 0
        self.same_reason_stop_blocks = 0
        self.last_stop_reason = None
        self.stop_blocked_after_tool_deny = False

    def reset_pretool_denies(self):
        self.consecutive_pretool_denies = 0
        self.same_reason_pretool_denies = 0
        self.last_pretool_reason = None

    def reset_blocks(self):
        self.reset_stop_blocks()
        self.reset_pretool_denies()

    def tool_progress(self):
        self.reset_blocks()
        self.had_tool_progress = True

    def observe_pretool_turn(self, turn):
        if turn is not None:
            if self.pretool_turn is not None and turn != self.pretool_turn:
                self.pretool_fused = False
                self.reset_blocks()
            self.pretool_turn = turn

    def pretool_block_warning(self, reason):
        reason_key = _fingerprint(' '.join(reason.split()))
        self.consecutive_pretool_denies += 1
        if self.last_pretool_reason == reason_key:
            self.same_reason_pretool_denies += 1
        else:
            self.last_pretool_reason = reason_key
            self.same_reason_pretool_denies = 1
        self.had_tool_progress = False
        self.context_injected_since_block = False
        if self.same_reason_pretool_denies >= 3 or self.consecutive_pretool_denies >= 4:
            self.pretool_fused = True
            return 'released PreToolUse after repeated external blocks without progress'
        return None

    def finish_turn(self):
        self.reset_blocks()
        self.pretool_fused = False
        self.had_tool_progress = False
        self.context_injected_since_block = False
        self.awaiting_new_turn_after_stop = True

    def update_entry(self, event, available, require_response, context):
        name = event['hook_event_name']
        if not available:
            if require_response:
                return
            self.entry_degraded = True
            self.awaiting_new_turn_after_stop = False
        if name == 'SessionStart':
            if available:
                self.entry_degraded = False
                self.pretool_fused = False
                self.reset_pretool_denies()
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
        stable_turn_changed = (
            turn is not None and self.entry_turn is not None
            and turn[0] == self.entry_turn[0] and turn[0] in {'turn_id', 'prompt_id', 'execution_num'}
            and turn != self.entry_turn
        )
        if turn is not None:
            self.entry_turn = turn
        if prompt is not None:
            self.entry_prompt = prompt
        new_turn = (new_input or self.awaiting_new_turn_after_stop) if name == 'UserPromptSubmit' else (
            new_input and self.awaiting_new_turn_after_stop
        )
        if new_turn or stable_turn_changed:
            self.pretool_fused = False
            self.reset_pretool_denies()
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


def get_policy_diagnostics(board, *, session_id=None, root_session_id=None, clear=False) -> list[dict]:
    """Return matching hook records. A session filter also matches CLI continuations."""
    with board.lock:
        records = getattr(board, '_hook_policy_diagnostics', ())
        if not records:
            return []
        matches = []
        retained = deque(maxlen=_DIAGNOSTIC_LIMIT) if clear else None
        for record in records:
            if (session_id is None or session_id in (record['session_id'], record['host_session_id'])) and (
                root_session_id is None or root_session_id == record['root_session_id']
            ):
                matches.append(dict(record))
            elif retained is not None:
                retained.append(record)
        if retained is not None:
            board._hook_policy_diagnostics = retained
        return matches


def _record_policy_diagnostic(board, extension_id, payload, reply):
    # Called while board.lock is held, after the extension result has been evaluated.
    records = getattr(board, '_hook_policy_diagnostics', None)
    if records is None:
        records = board._hook_policy_diagnostics = deque(maxlen=_DIAGNOSTIC_LIMIT)
    records.append({
        **{key: payload[key] for key in (
            'session_id', 'host_session_id', 'root_session_id', 'provider', 'hook_event_name',
        )},
        'extension_id': extension_id,
        'reason': reply.reason_summary,
        'consecutive_denials': reply.consecutive_denials,
        'fused': reply.fused,
    })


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


def needs_entry_policy_preflight(board, provider, session_id, *, root_session_id=None) -> bool:
    """Check whether the worker's prompt-entry policy needs a retry before dispatch."""
    if _hook_bridge_disabled() or _is_worktree_deploy_session(board, (session_id, root_session_id)):
        return False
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
            if guard is None or guard.entry_degraded or not guard.initial_prompt_entry_settled:
                return True
    return False


def _prompt_entry_event(provider):
    return 'PreInvocation' if provider == 'antigravity' else 'UserPromptSubmit'


def probe_entry_policy(board, *, provider, session_id, root_session_id, role_id, cwd='', prompt='',
                       archive_mode='coordinator_write', is_coordinator=True, model='') -> dict:
    """Retry policy lookup through the worker's normal prompt-entry path."""
    return request_policy(board, {
        'hook_event_name': _prompt_entry_event(provider),
        'provider': provider, 'session_id': session_id, 'root_board_sid': session_id,
        'team_root_session_id': root_session_id, 'team_role_id': role_id,
        'is_coordinator': bool(is_coordinator), 'archive_mode': archive_mode,
        'cwd': cwd, 'prompt': prompt, 'model': model,
    })


def _dictionary(value):
    return value if isinstance(value, dict) else {}


def _ordered_text(values):
    return list(dict.fromkeys(value.strip() for value in values if isinstance(value, str) and value.strip()))


def _reason(output, *, legacy=False):
    specific = _dictionary(output.get('hookSpecificOutput'))
    if legacy:
        reasons = _ordered_text((specific.get('permissionDecisionReason'), output.get('reason'), output.get('message')))
        return (reasons or ['研发工作流策略拒绝本次操作。'])[:1]
    reasons = _ordered_text((output.get('reason'), output.get('permissionDecisionReason'),
                             specific.get('permissionDecisionReason'), output.get('stopReason'),
                             output.get('message')))
    return reasons or ['扩展策略拒绝本次操作。']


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
    timeout = payload['client_timeout_ms'] / 1000
    return archive_bridge._post_json(extension.policy_path, payload, timeout=timeout,
                                     disabled=False, extension=extension)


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


def _extension_result(response, payload, event, guard, *, legacy, enforce, require_response, local_block, fail_closed):
    name = event['hook_event_name']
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
    available = response.get('ok') is not False and (
        (response.get('ok') is True and 'output' in response and output == {})
        or decision in ('allow', 'deny', 'block', 'continue')
        or permission in ('allow', 'deny') or nested_permission in ('allow', 'deny')
        or isinstance(context or nested, str) or (not legacy and (bool(contexts) or halt))
    )
    if name in _PROMPT_ENTRY_EVENTS or name == 'PreToolUse':
        # A host's explicit turn ID is stable across invocations of the same turn.
        guard.observe_pretool_turn(event.get('turn_id'))
    if name in _ENTRY_EVENTS:
        guard.update_entry(event, available, require_response, contexts)
    recovery = payload.get('goal_recovery')
    step = policy.get('goal_archive_step')
    receipt = (step if contexts and response.get('ok') is not False and recovery
               and type(step) is int and step == recovery['checkpoint_step'] else None)

    stop_reason = None
    if legacy and halt and (
        name in _ENTRY_EVENTS or (name == 'PreToolUse' and payload['provider'] == 'antigravity')
    ):
        stop_reason = next(iter(_ordered_text((policy.get('stopReason'),))), '工作流上下文恢复失败')
    if legacy:
        denied = _blocked(policy, name)
    else:
        denied = (decision in ('deny', 'block') or permission == 'deny' or nested_permission == 'deny'
                  or halt or (name == 'Stop' and decision == 'continue'))
    if name == 'Stop' and (payload['subagent'] or (payload['is_team_session'] and not payload['is_coordinator'])):
        denied = False
    reasons = [_READONLY_REASON] if fail_closed and not available else []
    if legacy and (reasons or local_block):
        return _ExtensionResult(contexts, receipt, reasons or [local_block], stop_reason)
    warning = None
    reason_summary = ''
    consecutive_denials = 0
    fused = False
    if denied or (name == 'PreToolUse' and stop_reason):
        external_reasons = _reason(policy, legacy=legacy) if denied else [stop_reason]
        reason = '\n\n'.join(external_reasons)[:_CONTEXT_LIMIT]
        reason_summary = ' '.join(reason.split())[:240]
        if not enforce:
            if guard.entry_degraded:
                warning = 'suppressed external block after entry policy failure'
            elif name == 'PreToolUse':
                if guard.pretool_fused:
                    return _ExtensionResult(contexts, receipt, reasons)
                warning = guard.pretool_block_warning(reason)
                consecutive_denials = guard.consecutive_pretool_denies
                fused = bool(warning)
            elif name == 'Stop':
                warning = guard.stop_block_warning(reason)
                consecutive_denials = guard.consecutive_stop_blocks
                fused = bool(warning)
        if warning:
            stop_reason = None
        elif denied:
            reasons.extend(external_reasons)
    elif name == 'Stop' and available and not reasons:
        guard.reset_stop_blocks()
    elif name == 'PreToolUse' and not enforce:
        guard.reset_pretool_denies()
    return _ExtensionResult(contexts, receipt, reasons, stop_reason, warning,
                            reason_summary, consecutive_denials, fused)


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
    disabled = _hook_bridge_disabled()
    extensions = [extension for extension in archive_bridge.hook_extensions()
                  if 'hook_policy' in extension.capabilities] if not disabled else []
    if name == 'PostToolUse':
        with board.lock:
            for extension in extensions:
                _policy_guard(board, (key, extension.id)).tool_progress()
        # Only registered extensions subscribed to this event need an HTTP request.
        if not any(extension.id is not None and extension.handles(name) for extension in extensions):
            return {}
    payload = _payload(board, event, *key[:2])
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
    read_only = payload['workflow_read_only'] or payload['team_turn_read_only']
    worker_read_only = payload['team_worker_read_only'] or payload['team_role_read_only']
    enforce = require_response or read_only or worker_read_only or event.get('enforce') is True
    tool_name = re.split(r'__|\.', str(payload['tool_name'] or ''))[-1].lower()
    tool = re.sub(r'[^a-z0-9]', '', tool_name)
    local_block = None
    operator_mention = payload.get('team_operator_mention')
    browser_block = (
        name == 'PreToolUse' and payload['is_team_session'] and payload['is_coordinator']
        and payload['team_role_id'] not in teams._OPERATOR_ROLE_IDS and operator_mention
        and _is_browser_tool(payload['tool_name'], payload['tool_input'])
    )
    if browser_block:
        local_block = (
            '编队主控禁止直接调用浏览器工具。请使用 '
            f'<tower-delegate to="{operator_mention}">浏览器操作任务</tower-delegate>'
            f' 委派给 @{operator_mention}。'
        )
    elif name == 'PreToolUse' and read_only and tool in _FILE_MUTATING_TOOLS:
        local_block = _READONLY_REASON
    elif name == 'PreToolUse' and worker_read_only:
        if tool in _FILE_MUTATING_TOOLS:
            local_block = _WORKER_FILE_REASON
        elif tool in _SHELL_TOOLS and (
            tool in _NON_COMMAND_SHELL_TOOLS or _is_mutating_shell_command(payload['tool_input'])
        ):
            local_block = _WORKER_SHELL_REASON
    fail_closed = require_response or (name == 'PreToolUse' and read_only and tool in _SHELL_TOOLS)
    enforce = bool(enforce or local_block or fail_closed)
    # This routing decision is local and must reach the host even if an extension is slow or denies for another reason.
    if browser_block:
        return {'block': local_block, 'enforced': enforce}
    targets = [] if is_deploy else [extension for extension in extensions if extension.handles(name)]
    requests = []
    with board.lock:
        for extension in targets:
            guard = _policy_guard(board, (key, extension.id))
            timeout = BLOCKING_TIMEOUT if name in _BLOCKING else ENTRY_TIMEOUT
            if name in _PROMPT_ENTRY_EVENTS and (not guard.initial_prompt_entry_settled or guard.entry_degraded):
                timeout = INITIAL_ENTRY_TIMEOUT
            request = dict(payload, client_timeout_ms=int(round(timeout * 1000)))
            if enforce:
                request['enforce'] = True
            elif (name in _BLOCKING or name == 'PreInvocation') and guard.entry_degraded:
                request['entry_policy_degraded'] = True
            requests.append(request)
    if len(targets) > 1:
        with ThreadPoolExecutor(max_workers=min(8, len(targets))) as executor:
            responses = list(executor.map(_request_extension, targets, requests))
    elif targets:
        responses = [_request_extension(targets[0], requests[0])]
    else:
        responses = []

    results = []
    with board.lock:
        for extension, response in zip(targets, responses):
            guard = _policy_guard(board, (key, extension.id))
            reply = _extension_result(
                response, payload, event, guard, legacy=extension.id is None, enforce=enforce,
                require_response=require_response, local_block=local_block, fail_closed=fail_closed,
            )
            results.append(reply)
            if reply.consecutive_denials >= 2 or reply.fused:
                _record_policy_diagnostic(board, extension.id, payload, reply)
        # The legacy result already applies its established local-rule precedence.
        result = _merge_policy_results(results, None if targets and targets[0].id is None else local_block,
                                       fail_closed)
        blocked = result.get('block') or result.get('stop_reason')
        if blocked:
            result['enforced'] = enforce
        if name == 'PreToolUse' and not blocked:
            for extension in extensions:
                _policy_guard(board, (key, extension.id)).tool_progress()
        elif name in {'Stop', 'Interrupt'} and (name == 'Interrupt' or not blocked):
            for extension in extensions:
                _policy_guard(board, (key, extension.id)).finish_turn()
    for extension, reply in zip(targets, results):
        if reply.warning:
            print(
                f'[hook-policy] WARNING: {reply.warning} session_id={payload["session_id"]!r} '
                f'root_session_id={payload["root_session_id"]!r} extension.id={extension.id!r} '
                f'provider={payload["provider"]} hook_event_name={name} reason={reply.reason_summary!r}',
                file=sys.stderr,
            )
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
    return request_policy(board, event, require_response=True).get('block')
