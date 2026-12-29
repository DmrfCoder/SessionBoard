"""Attribute workspace changes using one role step's native tool calls."""
from collections import Counter
import json
import logging
import os
from pathlib import Path
import re
import shlex
import threading
import time

import antigravity_sessions
import claude_sessions
import cli_continuations

from tatai.core import team_policy, teams
from tatai.core.transcripts import read_raw_host_transcript
from tatai.core.turn_metrics import parse_timestamp_seconds

_DELETION_SUFFIX = ' (已删除/还原)'
_LOG = logging.getLogger(__name__)


def _relative_path(cwd, value):
    if not cwd or not isinstance(value, str) or not value or '\0' in value:
        return None
    root = os.path.realpath(cwd)
    path = os.path.join(root, os.path.expanduser(value))
    resolved = os.path.realpath(path)
    if os.path.commonpath((root, resolved)) != root or resolved == root:
        return None
    relative = os.path.relpath(path, root)
    if relative == '..' or relative.startswith('../'):
        # The tool may use an alternate spelling of the workspace (for example a symlink).
        relative = os.path.relpath(resolved, root)
    return relative


def _external_path(cwd, value):
    if not cwd or not isinstance(value, str) or not value or '\0' in value:
        return None
    value = team_policy.normalize_changed_path(value)
    if not (os.path.isabs(value) or value.startswith('~') or '..' in value.split(os.sep)):
        return None
    expanded = os.path.expanduser(value)
    if expanded.startswith('~'):
        return None
    root = os.path.realpath(cwd)
    path = os.path.realpath(os.path.join(root, expanded))
    if team_policy.is_ephemeral_temp_path(path):
        return None
    return path if os.path.commonpath((root, path)) != root else None


def resolve_external_scope_roots(cwd, scope_paths, max_roots=6):
    """Group external targets by Git root or by their closest scoped directory."""
    protected = {os.path.abspath(os.sep), os.path.realpath(os.path.expanduser('~'))}
    roots = {}
    for scope in teams.normalize_delegate_scope(scope_paths):
        path = _external_path(cwd, scope)
        if path is None or path in protected:
            continue
        folder = path if os.path.isdir(path) else os.path.dirname(path)
        root = folder
        while folder not in protected:
            if os.path.exists(os.path.join(folder, '.git')):
                root = folder
                break
            folder = os.path.dirname(folder)
        if root in roots or len(roots) < max_roots:
            relative = os.path.relpath(path, root)
            scopes = roots.setdefault(root, [])
            if relative not in scopes:
                scopes.append(relative)
    return roots


class ActiveWorkspaceClaims:
    """Paths claimed by Tower turns sharing a working directory in this process."""

    _lock = threading.Lock()
    _workspaces = {}

    @classmethod
    def _prune(cls, now):
        for cwd, sessions in list(cls._workspaces.items()):
            for sid, claim in list(sessions.items()):
                if claim['released_at'] is not None and now - claim['released_at'] >= claim['grace_seconds']:
                    del sessions[sid]
            if not sessions:
                del cls._workspaces[cwd]

    @classmethod
    def _record(cls, cwd, root_sid, field, paths):
        if not cwd or not root_sid:
            return
        workspace = os.path.realpath(cwd)
        paths = [paths] if isinstance(paths, str) else list(paths or ())
        relative_paths = {
            path for value in paths
            if isinstance(value, str) and (path := _relative_path(workspace, value.removesuffix(_DELETION_SUFFIX)))
        }
        if not relative_paths and (field == 'touched' or (
            paths and all(_external_path(workspace, value) for value in paths)
        )):
            return
        with cls._lock:
            cls._prune(time.monotonic())
            sessions = cls._workspaces.setdefault(workspace, {})
            claim = sessions.get(root_sid)
            if claim is None or claim['released_at'] is not None:
                claim = sessions[root_sid] = {'scopes': set(), 'touched': set(), 'released_at': None}
            claim[field].update(relative_paths)
            claim['has_scopes'] = bool(claim['scopes'])

    @classmethod
    def register_scope(cls, cwd, root_sid, scope_paths):
        cls._record(cwd, root_sid, 'scopes', scope_paths)

    @classmethod
    def record_touched(cls, cwd, root_sid, paths):
        cls._record(cwd, root_sid, 'touched', paths)

    @classmethod
    def release_session(cls, cwd, root_sid, grace_seconds=15.0):
        if not cwd or not root_sid:
            return
        with cls._lock:
            now = time.monotonic()
            cls._prune(now)
            claim = cls._workspaces.get(os.path.realpath(cwd), {}).get(root_sid)
            if claim is not None and claim['released_at'] is None:
                claim.update(released_at=now, grace_seconds=grace_seconds)

    @classmethod
    def other_sessions_claimed_paths(cls, cwd, root_sid, *, snapshot_started_at=None):
        if not cwd:
            return set()
        with cls._lock:
            cls._prune(time.monotonic())
            return {
                path
                for sid, claim in cls._workspaces.get(os.path.realpath(cwd), {}).items()
                if sid != root_sid
                if (snapshot_started_at is None or claim['released_at'] is None
                    or claim['released_at'] >= snapshot_started_at)
                for path in claim['scopes'] | claim['touched']
            }

    @classmethod
    def has_other_unscoped_active_session(cls, cwd, root_sid, snapshot_started_at=None):
        if not cwd:
            return False
        with cls._lock:
            cls._prune(time.monotonic())
            return any(
                sid != root_sid and not claim['has_scopes']
                and (claim['released_at'] is None or (
                    snapshot_started_at is not None and claim['released_at'] >= snapshot_started_at
                ))
                for sid, claim in cls._workspaces.get(os.path.realpath(cwd), {}).items()
            )

    @classmethod
    def clear_all(cls):
        with cls._lock:
            cls._workspaces.clear()


_READONLY_COMMANDS = frozenset(
    'rg grep egrep fgrep cat head tail less more ls wc pwd stat file which type echo printf '
    'true false basename dirname realpath readlink cut sort uniq tr nl'.split()
)
_FIND_WRITES = frozenset(
    '-delete -exec -execdir -ok -okdir -fprint -fprint0 -fprintf -fls'.split()
)
_GIT_READS = frozenset(
    'status diff log show rev-parse rev-list ls-files ls-tree blame grep describe shortlog '
    'reflog cat-file merge-base name-rev symbolic-ref'.split()
)
_GIT_READ_CONFIG = frozenset({'core.quotepath', 'color.ui', 'core.abbrev'})
_SHELL_TOKEN = re.compile(
    r"""(?P<quoted>'[^']*'|"(?:(?:\\[^\n])|[^"\\])*"|\\[^\n])"""
    r"""|(?P<separator>&&|\|\||[|;])|(?P<unsafe>[&<>(){}$\n\r#"'\\])"""
)


def _has_long_option(args, blocked):
    # Git and GNU tools commonly accept unique prefixes of their long options.
    return any(
        len(option) > 2 and option.startswith('--') and any(flag.startswith(option) for flag in blocked)
        for arg in args if (option := arg.partition('=')[0])
    )


def _readonly_git(args):
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in {'--no-pager', '--no-optional-locks'}:
            index += 1
        elif arg in {'-C', '-c'} and index + 1 < len(args):
            if arg == '-c':
                key, eq, _ = args[index + 1].partition('=')
                if not eq or (key.lower() not in _GIT_READ_CONFIG and not key.lower().startswith('color.')):
                    return False
            index += 2
        else:
            break
    if index == len(args):
        return False
    subcommand, *options = args[index:]
    if subcommand == 'branch':
        return all(
            re.fullmatch(r'-[arv]+', option) or option.startswith('--format=') or
            option in {'--all', '--remotes', '--verbose', '--list', '--show-current'}
            for option in options
        )
    if subcommand not in _GIT_READS:
        return False
    if _has_long_option(options, {
        '--output', '--ext-diff', '--textconv', '--open-files-in-pager', '--filters', '--show-signature',
    }) or (subcommand == 'grep' and any(re.match(r'^-[^-]*O', arg) for arg in options)):
        return False
    if subcommand == 'symbolic-ref':
        flags = {'-q', '--quiet', '--short', '--no-recurse', '--recurse', '--'}
        return len([option for option in options if option not in flags]) == 1 and not any(
            option.startswith('-') and option not in flags for option in options
        )
    if subcommand == 'reflog':
        return not options or options[0] in {'show', 'list', 'exists'}
    return True


_SED_ADDRESS = r"(?:\d+|\$|/(?:\\.|[^/\\])*/)"
_SED_SIMPLE = re.compile(rf"(?:{_SED_ADDRESS}(?:\s*,\s*{_SED_ADDRESS})?\s*!?\s*)?[pPdDgGhHnNqxXz=]")
_SED_SUBSTITUTE = re.compile(
    rf"(?:{_SED_ADDRESS}(?:\s*,\s*{_SED_ADDRESS})?\s*!?\s*)?"
    r"s(?P<sep>[^\s\\])(?:\\.|(?!(?P=sep))[^\\])*"
    r"(?P=sep)(?:\\.|(?!(?P=sep))[^\\])*(?P=sep)[gIp0-9]*",
)


def _readonly_sed(args):
    scripts = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in {'-e', '--expression'}:
            index += 1
            if index == len(args):
                return False
            scripts.append(args[index])
        elif arg.startswith('--expression='):
            scripts.append(arg.partition('=')[2])
        elif arg.startswith('-e') and not arg.startswith('--'):
            scripts.append(arg[2:])
        elif arg == '--':
            index += 1
            break
        elif not arg.startswith('-'):
            break
        elif arg not in {'--quiet', '--silent', '--regexp-extended', '--unbuffered'} and not re.fullmatch(r'-[nErsu]+', arg):
            return False
        index += 1
    if not scripts and index < len(args):
        scripts.append(args[index])
        index += 1
    # Options can follow operands on GNU sed, so reject unparsed switches.
    if not scripts or any(arg.startswith('-') and arg != '-' for arg in args[index:]):
        return False
    return all(
        _SED_SIMPLE.fullmatch(statement) or _SED_SUBSTITUTE.fullmatch(statement)
        for script in scripts for part in re.split(r'[;\n]', script)
        if (statement := part.strip())
    )


def _readonly_segment(segment):
    try:
        words = shlex.split(segment)
    except ValueError:
        return False
    if not words:
        return False
    name, *args = words
    if name == 'git':
        return _readonly_git(args)
    if name == 'find':
        return not _FIND_WRITES.intersection(args)
    if name == 'sed':
        return _readonly_sed(args)
    if name == 'awk':
        return (
            not any(arg.startswith(('-f', '-i', '-l', '-W', '-E')) for arg in args)
            and not _has_long_option(args, {'--file', '--include', '--load', '--exec'})
            and not any(re.search(r'system\s*\(|[@][a-z]+|[>|]', arg) for arg in args)
        )
    if name == 'rg' and _has_long_option(args, {'--pre', '--hostname-bin'}):
        return False
    if name == 'sort' and (_has_long_option(args, {'--output', '--compress-program'}) or any(
        re.match(r'^-[^-]*o', arg) for arg in args
    )):
        return False
    if name == 'file' and (_has_long_option(args, {'--compile'}) or any(
        re.match(r'^-[^-]*C', arg) for arg in args
    )):
        return False
    if name == 'uniq':
        # uniq accepts an output filename as its second positional argument.
        option_end = args.index('--') if '--' in args else len(args)
        operands = [arg for arg in args[:option_end] if not arg.startswith('-') or arg == '-']
        return len(operands) + len(args[option_end + 1:]) <= 1
    if name in {'less', 'more'} and (
        _has_long_option(args, {'--log-file', '--LOG-FILE', '--lesskey-file', '--lesskey-src'})
        or any(arg.startswith('+') or re.match(r'^-[^-]*[oOk]', arg) for arg in args)
    ):
        return False
    return name in _READONLY_COMMANDS


def _verification_segment(segment):
    try:
        words = shlex.split(segment)
    except ValueError:
        return False
    if not words:
        return False
    name, *args = words
    if name in {'pytest', 'unittest', 'vitest', 'jest'}:
        return True
    if re.fullmatch(r'python(?:3(?:\.\d+)?)?', name):
        if args[:1] == ['-B']:
            args = args[1:]
        return args[:2] in (['-m', 'unittest'], ['-m', 'pytest'])
    if name == 'make':
        return bool(args and re.fullmatch(r'test(?:-[\w-]+)?', args[0]) and all('=' in arg for arg in args[1:]))
    return (name, args[:1]) in (('node', ['--test']), ('cargo', ['test']), ('go', ['test']))


def _shell_segments_match(cmd, predicate):
    if not isinstance(cmd, str) or not cmd.strip() or any(marker in cmd for marker in ('…', '$(', '`', '\0')):
        return False
    start = 0
    for token in _SHELL_TOKEN.finditer(cmd):
        if token.lastgroup == 'unsafe' or (token.group().startswith('"') and '$' in token.group()):
            return False
        if token.lastgroup == 'separator':
            if not predicate(cmd[start:token.start()]):
                return False
            start = token.end()
    return predicate(cmd[start:])


def is_readonly_shell_command(cmd):
    """Accept only simple read commands and compositions of read commands."""
    return _shell_segments_match(cmd, _readonly_segment)


_READ_KINDS = {'read', 'search', 'web', 'question'}
_EDIT_NAMES = set(
    'edit edit_file write write_file multiedit notebookedit apply_patch replace_file_content '
    'multi_replace_file_content write_to_file create_file delete_file'.split()
)
_COMMAND_NAMES = set(
    'bash exec_command shell shell_command run_command command_status send_command_input write_stdin '
    'terminal container.exec'.split()
)
_META_TOOLS = set(
    'update_focus update_steps list_plugin_accounts search_marketplace todowrite todoread '
    'tasklist taskget taskcreate taskupdate listmcpresourcestool readmcpresourcestool update_plan'.split()
)
_META_ACTIONS = {
    'manage_task': {'list', 'status'}, 'manage_subagents': {'list'}, 'swarm': {'status', 'models'},
}
_PATH_KEYS = (
    'path', 'paths', 'absolute_path', 'absolutepath', 'file_path', 'filepath', 'target_file', 'targetfile',
    'file', 'filename', 'notebook_path', 'notebookpath',
)
_PATCH_PATH = re.compile(r'^\*{3} (?:(?:Update|Add|Delete) File|Move to):[ \t]*(.+)$', re.MULTILINE)
_HOST_CACHES = {
    'antigravity': ('agy', '_agy_file_caches'),
    'claude': ('claude', '_claude_file_caches'),
    'codex': ('codex', '_codex_file_caches'),
}


def _raw_transcript_paths(board, worker_sid, transcript):
    # The formatted host reader populates the root and continuation file caches.
    task = (getattr(board, 'sessions', None) or {}).get(worker_sid) or {}
    provider = task.get('provider')
    for host, (prefix, attr) in _HOST_CACHES.items():
        if provider and provider != host:
            continue
        cache = getattr(board, attr, None) or {}
        root = (cache.get(f'{prefix}:{worker_sid}:root') or {}).get('path')
        if not root and host == 'antigravity' and (
            provider == host or transcript.get('source') == 'antigravity_transcript'
        ):
            native_id = task.get('native_session_id')
            if native_id:
                hints = getattr(board, 'antigravity_transcripts', None) or {}
                root = antigravity_sessions.find_transcript(native_id, hints.get(worker_sid))
        if not root and not cache:
            continue
        continuation = cli_continuations.get(worker_sid) or {}
        child_paths = [
            (cache.get(f"{prefix}:{segment.get('cli_id')}") or {}).get('path')
            for segment in continuation.get('cli_chain') or ()
        ]
        paths = {Path(path) for path in (root, *child_paths) if path}
        if paths:
            return host, paths
    return None, set()


def _calls_from_raw_record(host, record):
    if host == 'antigravity':
        if record.get('type') != 'PLANNER_RESPONSE':
            return []
        return [(call.get('name'), call.get('args')) for call in record.get('tool_calls') or () if isinstance(call, dict)]
    if host == 'claude':
        if record.get('type') != 'assistant' or record.get('isSidechain'):
            return []
        parts = (record.get('message') or {}).get('content')
        return [
            (part.get('name'), part.get('input')) for part in parts if isinstance(part, dict)
            and part.get('type') == 'tool_use' and part.get('name') != claude_sessions.WRAP_UP_TOOL
        ] if isinstance(parts, list) else []
    payload = record.get('payload')
    if record.get('type') != 'response_item' or not isinstance(payload, dict):
        return []
    kind = payload.get('type')
    if kind == 'web_search_call':
        return [('web_search', {})]
    if kind in {'function_call', 'custom_tool_call'}:
        return [(payload.get('name'), payload.get('arguments') if kind == 'function_call' else payload.get('input'))]
    return []


def _read_raw_calls(board, worker_sid, transcript, step_messages):
    # Codex and Claude can merge many call records into one displayed message.
    # Use the new dialogue's time interval to recover all calls from those records.
    times = [parse_timestamp_seconds(message.get('timestamp')) for message in step_messages]
    times = [timestamp for timestamp in times if timestamp is not None]
    if not times:
        return []
    host, paths = _raw_transcript_paths(board, worker_sid, transcript)
    start, end = min(times), max(times)
    calls = []
    for path in paths:
        try:
            with path.open('rb') as stream:
                for line in stream:
                    try:
                        record = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if not isinstance(record, dict):
                        continue
                    when = parse_timestamp_seconds(record.get('created_at') or record.get('timestamp'))
                    if when is not None and start <= when <= end:
                        calls.extend(_calls_from_raw_record(host, record))
        except OSError:
            continue
    return calls


def _tool_arguments(value):
    value = antigravity_sessions._decode_arg(value)
    if isinstance(value, dict):
        return {key.lower(): antigravity_sessions._decode_arg(item) for key, item in value.items()}
    return {}


def _edit_paths(name, raw_args, args):
    if name == 'apply_patch':
        patch = args.get('patch') or args.get('input') or raw_args
        if isinstance(patch, str):
            return _PATCH_PATH.findall(patch)

    paths = []
    for key in _PATH_KEYS:
        value = args.get(key)
        if isinstance(value, str):
            paths.append(value)
        elif isinstance(value, list):
            paths.extend(item for item in value if isinstance(item, str))
    for key in ('files', 'edits', 'changes'):
        group = args.get(key)
        if isinstance(group, list):
            for item in group:
                if isinstance(item, dict):
                    paths.extend(_edit_paths('', item, _tool_arguments(item)))
    return paths


def inspect_step_tool_trajectory(board, worker_sid, *, baseline_count=0, cwd=''):
    trajectory = {
        'available': False, 'mode': 'unavailable', 'edited_paths': [], 'edited_basenames': set(),
        'external_edited_paths': [],
        'has_mutating_command': False, 'has_unknown_writer': False,
    }
    if not worker_sid:
        return trajectory
    try:
        transcript = read_raw_host_transcript(board, worker_sid) or {}
    except Exception:
        _LOG.debug('Unable to read tool trajectory for worker %s', worker_sid, exc_info=True)
        return trajectory
    messages = (transcript.get('messages') or [])[max(0, baseline_count):]
    step_messages = [message for message in messages if isinstance(message, dict)]
    assistant = [message for message in step_messages if message.get('role') == 'assistant']
    if not assistant:
        return trajectory

    from tatai.hosts.antigravity.transcript import _antigravity_tool_kind
    from tatai.hosts.claude.transcript import _claude_tool_kind
    from tatai.hosts.codex.transcript import _codex_tool_kind

    summaries = [step for message in assistant for step in message.get('tool_steps') or () if isinstance(step, dict)]
    try:
        raw_calls = _read_raw_calls(board, worker_sid, transcript, step_messages)
    except (OSError, ValueError):
        _LOG.debug('Unable to read raw tool calls for worker %s', worker_sid, exc_info=True)
        raw_calls = []
    raw_counts = Counter(str(name or '').strip().lower() for name, _ in raw_calls)
    calls = [(name, '', args, '', True) for name, args in raw_calls]
    summary_counts = Counter()
    for step in summaries:
        summary_counts[str(step.get('name') or '').strip().lower()] += step.get('count') or 1
    for step in summaries:
        name = step.get('name')
        key = str(name or '').strip().lower()
        if raw_counts[key] < summary_counts[key]:
            calls.append((
                name, step.get('kind'), step.get('args') or step.get('input') or step.get('arguments'),
                step.get('summary') or '', False,
            ))
    edits = set()
    external_edits = {}
    verification_only = True
    has_edit = False
    for raw_name, kind, raw_args, summary, is_raw in calls:
        name = str(raw_name or '').strip().lower()
        if name != 'container.exec':
            name = name.rsplit('.', 1)[-1]
        if not kind:
            kind = next((k for k in (
                _codex_tool_kind(name), _claude_tool_kind(name), _antigravity_tool_kind(name),
            ) if k != 'tool'), 'tool')
        args = _tool_arguments(raw_args)
        action = str(args.get('action') or (summary.partition(' ')[0] if name == 'swarm' else summary)).strip().lower()
        subagent_type = str(args.get('typename') or summary.partition(' · ')[0]).strip().lower()
        if kind in _READ_KINDS or name in _META_TOOLS:
            continue
        if name in _META_ACTIONS and action in _META_ACTIONS[name]:
            continue
        if name == 'invoke_subagent' and subagent_type == 'research':
            continue
        if kind == 'command' or name in _COMMAND_NAMES:
            command = next((args[key] for key in ('commandline', 'cmd', 'command', 'shell_command', 'command_line')
                            if key in args), summary)
            if isinstance(command, list) and all(isinstance(arg, str) for arg in command):
                command = shlex.join(command)
            if not is_readonly_shell_command(command):
                trajectory['has_mutating_command'] = True
                verification_only = verification_only and _shell_segments_match(
                    command, lambda segment: _readonly_segment(segment) or _verification_segment(segment),
                )
        elif kind == 'edit' or name in _EDIT_NAMES:
            has_edit = True
            paths = _edit_paths(name, raw_args, args)
            # Summaries have only basenames in the native readers. A full path
            # outside the workspace must never turn into an in-repo basename.
            summary_paths = []
            if not paths and not is_raw and isinstance(summary, str):
                if name == 'apply_patch' and any(marker in summary for marker in (' 等 ', '个文件', '…')):
                    trajectory['has_unknown_writer'] = True
                    continue
                if '…' in summary:
                    continue
                for value in (summary.split(', ') if name == 'apply_patch' else [summary]):
                    if '/' in value:
                        summary_paths.append(value)
                    elif value:
                        trajectory['edited_basenames'].add(value)
            for value in paths or summary_paths:
                value = value.rstrip('\r')
                path = _relative_path(cwd, value)
                if path:
                    edits.add(path)
                    if paths:
                        trajectory['edited_basenames'].add(os.path.basename(path))
                elif external := _external_path(cwd, value):
                    if not team_policy.is_ephemeral_temp_path(external):
                        external_edits[external] = None
        else:
            trajectory['has_unknown_writer'] = True

    trajectory['available'] = True
    trajectory['edited_paths'] = sorted(edits)
    trajectory['external_edited_paths'] = list(external_edits)
    trajectory['edited_basenames'].difference_update(os.path.basename(path) for path in external_edits)
    if trajectory['has_mutating_command'] and verification_only:
        trajectory['verification_commands_only'] = True
    if trajectory['has_mutating_command'] or trajectory['has_unknown_writer']:
        trajectory['mode'] = 'shell_or_unknown'
    else:
        trajectory['mode'] = 'explicit_edits' if has_edit else 'none'
    return trajectory


def _matches_scope(path, scope_paths):
    return any(scope == '.' or path == scope or path.startswith(scope + '/') for scope in scope_paths)


def _local_scope_paths(cwd, scope_paths):
    return [
        path for scope in scope_paths or ()
        if (path := '.' if scope == '.' else _relative_path(cwd, scope))
    ]


def _filter_files_by_scope(changed_files, scope_paths, *, fallback=True):
    """Filter workspace changes against repository-relative paths or directories."""
    norm_scopes = teams.normalize_delegate_scope(scope_paths)
    matched = []
    for entry in changed_files or ():
        paths = teams.normalize_delegate_scope([str(entry or '').removesuffix(_DELETION_SUFFIX)])
        if paths and _matches_scope(paths[0], norm_scopes):
            matched.append(entry)
    return matched if matched or (norm_scopes and not fallback) else list(changed_files or ())


def _exclude_scope_files(changed_files, scope_paths):
    if not scope_paths:
        return changed_files
    covered = set(_filter_files_by_scope(changed_files, scope_paths, fallback=False))
    return [path for path in changed_files if path not in covered]


def attribute_step_changed_files(
    cwd, root_sid, raw_diff, trajectory, *, read_only=False, parallel_group=False,
    norm_scope_paths=None, sibling_scope_paths=None, snapshot_started_at=None, external_changed_files=(),
):
    if read_only:
        return [], None
    scoped = bool(parallel_group and norm_scope_paths)
    if not raw_diff or trajectory['mode'] == 'none':
        return [], [] if scoped else None

    edited = set(trajectory['edited_paths'])
    scope_paths = norm_scope_paths or ()
    external_changed = bool(external_changed_files or trajectory.get('external_edited_paths'))
    if (external_changed and not edited and scope_paths
            and all(_external_path(cwd, scope) for scope in scope_paths)):
        return [], [] if scoped else None
    local_scopes = _local_scope_paths(cwd, scope_paths)
    if trajectory['mode'] == 'explicit_edits':
        basenames = trajectory['edited_basenames'] if not edited else set()
        changed = [
            entry for entry in raw_diff
            if (path := entry.removesuffix(_DELETION_SUFFIX)) in edited or os.path.basename(path) in basenames
        ]
    else:
        # A turn that ended before this snapshot cannot account for its delta.
        claims = ActiveWorkspaceClaims.other_sessions_claimed_paths(
            cwd, root_sid, snapshot_started_at=snapshot_started_at,
        )
        own = {
            entry for entry in raw_diff
            if (path := entry.removesuffix(_DELETION_SUFFIX)) in edited
            or _matches_scope(path, local_scopes)
        }
        foreign = set(_filter_files_by_scope(raw_diff, list(claims), fallback=False)) if claims else set()
        other_unscoped_active = ActiveWorkspaceClaims.has_other_unscoped_active_session(
            cwd, root_sid, snapshot_started_at=snapshot_started_at,
        )
        # Preserve fallback for genuinely mutating commands with ambiguous claims
        # while preferring positive attribution when the competing write is clear.
        verification_only = trajectory.get('verification_commands_only') and not trajectory.get('has_unknown_writer')
        anchored = ((own or edited or external_changed) and (other_unscoped_active or verification_only)) or (
            not parallel_group and local_scopes and (own or edited) and foreign and foreign.isdisjoint(own)
        )
        changed = [
            entry for entry in raw_diff if entry in own or (not anchored and entry not in foreign)
        ]
    if not scoped:
        return changed, None
    own = _filter_files_by_scope(changed, local_scopes, fallback=False) if local_scopes else []
    if sibling_scope_paths is not None:
        # Unclaimed changes still count when no file in the step's own scope changed.
        own = own or _exclude_scope_files(changed, sibling_scope_paths)
        return own, own
    return own or changed, own
