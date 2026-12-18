"""Validate CLI identity claims before they can affect Hook routing or policy."""
from functools import lru_cache
from pathlib import Path
import sys


_ACTIVE_FOLLOWUP_STATUSES = frozenset({'starting', 'running', 'waiting_relay'})


def _pid(value):
    return value if type(value) is int and 0 < value <= 2**31 - 1 else None


@lru_cache(maxsize=1)
def _darwin_proc_pidinfo():
    import ctypes

    query = ctypes.CDLL('/usr/lib/libSystem.B.dylib').proc_pidinfo
    query.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    query.restype = ctypes.c_int
    return query


def _parent_pid(pid):
    """Read a process parent directly from the OS, without spawning a command."""
    if _pid(pid) is None:
        return None
    try:
        if sys.platform == 'darwin':
            import ctypes

            buf = ctypes.create_string_buffer(136)
            # PROC_PIDTBSDINFO; proc_bsdinfo.pbi_ppid starts at byte 16.
            if _darwin_proc_pidinfo()(pid, 3, 0, buf, len(buf)) == len(buf):
                return ctypes.c_uint32.from_buffer(buf, 16).value
        elif sys.platform.startswith('linux'):
            stat = Path(f'/proc/{pid}/stat').read_bytes()
            # The command name can contain whitespace and parentheses.
            return int(stat.rsplit(b')', 1)[1].split()[1])
    except (OSError, AttributeError, IndexError, ValueError):
        pass
    return None


def is_pid_descendant(pid, ancestor_pid, *, max_depth=16):
    """Return None if ancestry cannot be determined within the query budget."""
    if _pid(pid) is None or _pid(ancestor_pid) is None:
        return None
    seen = set()
    for depth in range(max_depth + 1):
        if pid == ancestor_pid:
            return True
        if pid <= 1 or pid in seen:
            return False
        if depth == max_depth:
            return None
        seen.add(pid)
        pid = _parent_pid(pid)
        if pid is None:
            return None
    return None


def _claim(raw, snake, camel):
    return raw.get(snake, raw.get(camel))


def _provider(value):
    return value.strip().lower() if isinstance(value, str) and value.strip() else None


def hook_runner_metadata(raw):
    """Extract optional provenance fields from either wire format."""
    return {
        'cli_provider': _provider(_claim(raw, 'cli_provider', 'cliProvider')),
        'cli_runner_env': _claim(raw, 'cli_runner_env', 'cliRunnerEnv') is True,
        'hook_ppid': _pid(_claim(raw, 'hook_ppid', 'hookPpid')),
    }


def _runner_provider(runner, fallback=None):
    if runner is None:
        return None
    import app_server_bridge
    from tatai.core.followup_state import _is_cli_runner

    bridge_cls = app_server_bridge.AppServerBridge
    if isinstance(bridge_cls, type) and isinstance(runner, bridge_cls):
        return 'codex'
    if _is_cli_runner(runner):
        return _provider(getattr(runner, 'provider', None)) or fallback
    return None


def _matches_process(runner, hook_ppid):
    pid = _pid(getattr(getattr(runner, 'process', None), 'pid', None))
    return not (pid and pid > 1 and hook_ppid and is_pid_descendant(hook_ppid, pid) is False)


def _invalidate(event, provider, reason, *, keep_launch=False):
    event.update(cli_runner=False, root_session_id=None, cli_provider=None, cli_runner_env=False, hook_ppid=None)
    if provider == 'antigravity' and not keep_launch:
        event['launch_id'] = None
    return _report(event, provider, reason)


def _report(event, provider, reason):
    sid = str(event.get('session_id') or '')[:120]
    print(f'[runner-identity] provider={provider} session_id={sid!r} reason={reason}', file=sys.stderr)
    return {'reason': reason}


def validate_hook_runner_claims(board, provider, event):
    """Sanitize claims in-place, returning a reason only when a claim was stripped."""
    cli_runner = _claim(event, 'cli_runner', 'cliRunner') is True
    root_sid = _claim(event, 'root_session_id', 'rootSessionId')
    root_sid = root_sid.strip() if isinstance(root_sid, str) and root_sid.strip() else None
    launch_id = _claim(event, 'launch_id', 'launchId') if provider == 'antigravity' else None
    launch_id = launch_id if isinstance(launch_id, str) and launch_id else None
    metadata = hook_runner_metadata(event)
    claimed_provider = metadata['cli_provider']
    if any(key in event for key in ('cli_provider', 'cliProvider', 'cli_runner_env', 'cliRunnerEnv',
                                    'hook_ppid', 'hookPpid')):
        event.update(metadata)
    if 'cli_runner' in event or 'cliRunner' in event:
        event['cli_runner'] = cli_runner
    if 'root_session_id' in event or 'rootSessionId' in event:
        event['root_session_id'] = root_sid
    if not (cli_runner or root_sid or launch_id or claimed_provider):
        return None

    sid = event.get('session_id')
    from_env = metadata['cli_runner_env']
    hook_ppid = metadata['hook_ppid']
    event.update(cli_runner=cli_runner, root_session_id=root_sid, **metadata)
    if provider == 'antigravity':
        event['launch_id'] = launch_id
    if not (root_sid or launch_id or from_env or claimed_provider):
        return None

    import cli_continuations
    import session_hosts

    explicit_mismatch = bool(claimed_provider and claimed_provider != provider)
    mapped_root = None
    if not explicit_mismatch and (root_sid != sid or from_env):
        mapped_root = (cli_continuations.root_for_child(sid, provider)
                       or cli_continuations.root_for_child(event.get('native_session_id'), provider))
    target_root = root_sid or mapped_root or sid
    with board.lock:
        task = getattr(board, 'sessions', {}).get(target_root)
        task_provider = (task.get('provider') or 'codex') if isinstance(task, dict) else None
        followup = getattr(board, 'followups', {}).get(target_root) or {}
        followup_provider = _provider(followup.get('provider'))
        followup_status = followup.get('status')
        bridge = followup.get('bridge')
        launch = (getattr(board, 'antigravity_launches', {}).get(launch_id) or {}).copy() if launch_id else {}

    launch_runner = launch.get('runner')
    launch_matches = bool(launch) and launch.get('session_id') in (None, sid)
    launch_live = launch_matches and not launch.get('error') and getattr(launch_runner, 'completed', False) is not True
    launch_supported = launch_live and _runner_provider(launch_runner, 'antigravity') == 'antigravity'
    launch_wrong_pid = from_env and launch_supported and not _matches_process(launch_runner, hook_ppid)
    launch_supported = launch_supported and not launch_wrong_pid

    if explicit_mismatch:
        return _invalidate(event, provider, 'provider_mismatch', keep_launch=not from_env and launch_live)

    bridge_provider = _runner_provider(bridge, followup_provider or task_provider)
    if root_sid or (from_env and mapped_root):
        known_providers = {task_provider, followup_provider, bridge_provider} - {None, ''}
        if known_providers - {provider}:
            return _invalidate(event, provider, 'root_provider_mismatch', keep_launch=launch_supported)
        owner = session_hosts.owner(target_root)
        # owner() synthesizes a Codex entry for unknown IDs for legacy callers.
        if owner and owner != {'session_id': target_root, 'provider': 'codex', 'native_session_id': target_root}:
            known_provider = owner.get('provider')
            if known_provider and known_provider != provider:
                return _invalidate(event, provider, 'root_provider_mismatch', keep_launch=launch_supported)

    registered_child = bool(
        mapped_root and mapped_root == target_root and target_root != sid
        and (cli_continuations.get(target_root) or {}).get('provider') == provider
    )
    bridge_live = (bridge_provider == provider and followup_status in _ACTIVE_FOLLOWUP_STATUSES
                   and getattr(bridge, 'completed', False) is not True)
    if bridge_live and from_env and not _matches_process(bridge, hook_ppid):
        return _invalidate(event, provider, 'runner_process_mismatch', keep_launch=launch_supported)
    if bridge_live and provider == 'codex':
        task_id = getattr(bridge, 'task_id', None)
        if task_id and not registered_child and sid not in (target_root, task_id, getattr(bridge, 'forked_from', None)):
            bridge_live = False
    if root_sid and root_sid != sid and not (registered_child or bridge_live):
        return _invalidate(event, provider, 'inactive_root', keep_launch=launch_supported)

    launch_rejected = launch_id and (
        (bool(launch) and not launch_matches) or (from_env and not launch_supported) or (cli_runner and not launch)
    )
    if launch_rejected:
        event['launch_id'] = None
    if from_env and cli_runner and not (launch_supported or bridge_live):
        return _invalidate(event, provider, 'runner_process_mismatch' if launch_wrong_pid else 'inactive_runner')
    if launch_rejected:
        return _report(event, provider, 'runner_process_mismatch' if launch_wrong_pid else 'invalid_launch')
    return None
