"""The Antigravity desktop app as a follow-up channel: direct local hub (`agentapi`) discovery and
presence-lock routing, background app wake, Sidecar fallback queue, and new-conversation binding."""
import json
import copy
from tatai.core.dispatch_provenance import set_session_dispatch_source
import logging
import os
from pathlib import Path
import re
import secrets
import struct
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import unquote, urlsplit

import antigravity_app_sidecar as sidecar_worker
import antigravity_sessions
import followup_outbox
import session_hosts

from tatai import identity, paths
from tatai.core import concurrency
from tatai.core.followup_state import _set_followup_state
from tatai.core.ids import UUID_TEXT
from tatai.core.observed import persist_observed
from tatai.core.runner_identity import is_pid_descendant
from tatai.hosts.adapter import SemVer, parse_version
from tatai.core.prompts import editable_prompt
from tatai.core.workspace import chat_folder
from tatai.hosts.antigravity.state import (
    antigravity_desktop_takeovers, antigravity_launches, antigravity_sidecar, antigravity_stops,
    get_antigravity_transport_mode,
)


ANTIGRAVITY_GEMINI_APP_PATH = '/Applications/Gemini.app'
ANTIGRAVITY_APP_PATH = '/Applications/Antigravity.app'
ANTIGRAVITY_WAKE_ENABLED = True
ANTIGRAVITY_DIRECT_HUB_ENABLED = True
SIDE_CAR_CLAIM_TIMEOUT = 15.0
_MID_TURN_JOB_PREFIX = 'sc_mid_'
DIRECT_WAKE_TIMEOUT = 8.0
DIRECT_AGENTAPI_TIMEOUT = 30.0
_antigravity_wake_lock = threading.Lock()
_antigravity_last_wake = 0.0
_LIBSYSTEM_PIDPATH = []
_direct_bridge_cache_lock = threading.Lock()
_direct_bridge_cache = {}
_running_direct_bridge_cache = {}
_DIRECT_BRIDGE_CACHE_TTL = 2.0
_DIRECT_BRIDGE_CACHE_LIMIT = 16

# Gemini's 2.31.0 language server binary includes the PreToolUse overwrite protocol field.
_MIN_PRE_TOOL_USE_OVERWRITE_VERSION = SemVer(2, 31, 0)
_OVERWRITE_HUB_CACHE_TTL = 2.0
_overwrite_hub_cache = None
_LS_VERSION = re.compile(
    r'v?(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}'
    r'(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?'
    r'(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?'
)


def _resolve_gemini_home(*, gemini_home=None, home=None):
    if gemini_home is not None:
        return Path(gemini_home)
    if home is not None:
        return Path(home) / '.gemini'
    return Path(antigravity_sessions.GEMINI_HOME)


def _allow_system_bundles(*, gemini_home=None, home=None):
    return bool(
        gemini_home is None
        and home is None
        and ANTIGRAVITY_WAKE_ENABLED
        and not os.environ.get('TATAI_TEST_GUARD_LOG')
    )


def _desktop_bundle_candidates(*, home=None):
    candidates = []
    if home is not None:
        user_apps = Path(home) / 'Applications'
        candidates.extend([user_apps / 'Gemini.app', user_apps / 'Antigravity.app'])
    else:
        candidates.extend([Path(ANTIGRAVITY_GEMINI_APP_PATH), Path(ANTIGRAVITY_APP_PATH)])
        if not os.environ.get('TATAI_TEST_GUARD_LOG'):
            user_apps = Path.home() / 'Applications'
            candidates.extend([user_apps / 'Gemini.app', user_apps / 'Antigravity.app'])
    seen = set()
    existing = []
    for item in candidates:
        key = str(item)
        if key in seen:
            continue
        seen.add(key)
        if os.path.isdir(key):
            existing.append(key)
    return existing


def wake_antigravity_app(now=None, *, force=False):
    """Best-effort macOS background wake of Gemini.app / Antigravity.app without stealing focus."""
    global _antigravity_last_wake
    if not ANTIGRAVITY_WAKE_ENABLED or sys.platform != 'darwin':
        return False
    bundles = _desktop_bundle_candidates()
    if not bundles:
        return False
    ts = time.time() if now is None else float(now)
    min_interval = 5.0 if force else 30.0
    with _antigravity_wake_lock:
        if ts - _antigravity_last_wake < min_interval:
            return False
        _antigravity_last_wake = ts
    try:
        subprocess.Popen(
            ['/usr/bin/open', '-g', '-j', '-a', bundles[0]],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except OSError:
        return False


def wake_antigravity_app_async(*, force=False):
    """Trigger `wake_antigravity_app` on a daemon thread without blocking HTTP responses."""
    if not ANTIGRAVITY_WAKE_ENABLED or sys.platform != 'darwin':
        return False
    threading.Thread(
        target=wake_antigravity_app,
        kwargs={'force': force} if force else {},
        daemon=True,
        name='agy-wake',
    ).start()
    return True


def _pid_is_alive(pid):
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _pid_executable_path(pid):
    if sys.platform != 'darwin':
        return ''
    if not _LIBSYSTEM_PIDPATH:
        import ctypes
        try:
            lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
            fn = lib.proc_pidpath
        except (OSError, AttributeError):
            fn = None
        _LIBSYSTEM_PIDPATH.append((fn, ctypes))
    fn, ctypes = _LIBSYSTEM_PIDPATH[0]
    if fn is None:
        return ''
    buf = ctypes.create_string_buffer(4096)
    try:
        length = fn(int(pid), buf, ctypes.sizeof(buf))
    except Exception:
        return ''
    if length <= 0:
        return ''
    return buf.value.decode('utf-8', 'replace')


def discover_local_hubs(*, gemini_home=None, home=None):
    """Discover live Antigravity / Gemini 2.0 local hub daemons from `<gemini_home>/antigravity/daemon/hub_*.json`."""
    if not ANTIGRAVITY_DIRECT_HUB_ENABLED:
        return []
    g_home = _resolve_gemini_home(gemini_home=gemini_home, home=home)
    daemon_dir = g_home / 'antigravity' / 'daemon'
    try:
        if not daemon_dir.is_dir() or daemon_dir.is_symlink():
            return []
        hub_files = sorted(daemon_dir.glob('hub_*.json'))
    except OSError:
        return []

    raw_hubs = []
    for path in hub_files:
        try:
            if path.is_symlink() or not path.is_file():
                continue
            st = path.stat()
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        pid = payload.get('pid')
        http_port = payload.get('httpPort')
        https_port = payload.get('httpsPort')
        if not isinstance(https_port, int) or isinstance(https_port, bool) or not (1 <= https_port <= 65535):
            https_port = None
        csrf_token = payload.get('csrfToken')
        if (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1
                or not isinstance(http_port, int) or isinstance(http_port, bool) or not (1 <= http_port <= 65535)
                or not isinstance(csrf_token, str) or not csrf_token.strip()):
            continue
        if not _pid_is_alive(pid):
            continue
        exe_path = _pid_executable_path(pid)
        exe_lower = exe_path.lower()
        hint_kind = str(payload.get('appKind') or '').strip().lower()
        if hint_kind == 'ide' or 'antigravity.app' in exe_lower or 'language_server' in exe_lower:
            priority = 1
        elif hint_kind == 'gemini' or 'gemini.app' in exe_lower:
            priority = 0
        else:
            priority = 0
        raw_hubs.append({
            'pid': pid,
            'http_port': http_port,
            'https_port': https_port,
            'csrf_token': csrf_token.strip(),
            'ls_version': str(payload.get('lsVersion') or ''),
            'priority': priority,
            'mtime': float(st.st_mtime),
            'exe_path': exe_path,
        })

    raw_hubs.sort(key=lambda h: (h['priority'], -h['mtime'], -h['http_port']))
    deduped = []
    seen_ports = set()
    for hub in raw_hubs:
        if hub['http_port'] in seen_ports:
            continue
        seen_ports.add(hub['http_port'])
        deduped.append(hub)
    return deduped


def _overwrite_hub_for_parent(hook_parent_pid):
    if type(hook_parent_pid) is not int or hook_parent_pid <= 1:
        return None, 'missing_parent_pid'
    global _overwrite_hub_cache
    snapshot = _overwrite_hub_cache
    if snapshot is None or time.monotonic() - snapshot[0] >= _OVERWRITE_HUB_CACHE_TTL:
        hubs_by_pid = {}
        for hub in discover_local_hubs():
            hubs_by_pid.setdefault(hub['pid'], []).append({
                'pid': hub['pid'], 'port': hub['http_port'], 'lsVersion': hub.get('ls_version'),
            })
        snapshot = _overwrite_hub_cache = (time.monotonic(), hubs_by_pid)
    hubs_by_pid = snapshot[1]
    matches = hubs_by_pid.get(hook_parent_pid)
    if matches is None:
        matches = []
        ancestry_unknown = False
        for pid, hubs in hubs_by_pid.items():
            descent = is_pid_descendant(hook_parent_pid, pid)
            if descent is True:
                matches.extend(hubs)
            elif descent is None:
                ancestry_unknown = True
        if ancestry_unknown and len(matches) == 1:
            return None, 'ancestry_unknown'
    if not matches:
        return None, 'no_matching_hub'
    if len(matches) != 1:
        return None, 'multiple_matching_hubs'
    return matches[0], None


def _overwrite_version_status(raw_version):
    match = _LS_VERSION.fullmatch(raw_version) if isinstance(raw_version, str) else None
    if not match:
        return 'invalid_version'
    prerelease = match[1]
    if prerelease and any(part.isdigit() and len(part) > 1 and part.startswith('0')
                          for part in prerelease.split('.')):
        return 'invalid_version'
    try:
        version = parse_version(raw_version)
    except ValueError:
        return 'invalid_version'
    if version is None:
        return 'invalid_version'
    return 'supported' if version >= _MIN_PRE_TOOL_USE_OVERWRITE_VERSION else 'version_below_minimum'


def supports_pre_tool_use_overwrite(hook_parent_pid, *, diagnostic=None):
    """Check the hub that launched the hook. Call outside the board lock."""
    hub, reason = _overwrite_hub_for_parent(hook_parent_pid)
    if hub is not None:
        reason = _overwrite_version_status(hub['lsVersion'])
    if diagnostic is not None:
        diagnostic.update(hub=hub, reason=reason)
    return reason == 'supported'


def resolve_direct_agentapi(*, gemini_home=None, home=None):
    """Resolve direct `agentapi` command without relying on Sidecar environment injection."""
    if not ANTIGRAVITY_DIRECT_HUB_ENABLED:
        return None
    g_home = _resolve_gemini_home(gemini_home=gemini_home, home=home)
    shim = g_home / 'antigravity' / 'bin' / 'agentapi'
    try:
        if shim.is_file() and os.access(shim, os.X_OK):
            return [str(shim)]
    except OSError:
        pass
    if _allow_system_bundles(gemini_home=gemini_home, home=home):
        app_helpers = [
            Path(ANTIGRAVITY_GEMINI_APP_PATH) / 'Contents' / 'Helpers' / 'agy',
            Path.home() / 'Applications' / 'Gemini.app' / 'Contents' / 'Helpers' / 'agy',
            Path(ANTIGRAVITY_APP_PATH) / 'Contents' / 'Resources' / 'app' / 'bin' / 'agy',
            Path(ANTIGRAVITY_APP_PATH) / 'Contents' / 'Resources' / 'bin' / 'agy',
        ]
        for candidate in app_helpers:
            try:
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return [str(candidate), 'agentapi']
            except OSError:
                continue
    return None


def direct_bridge_available(*, gemini_home=None, home=None, require_running=False):
    """True when Tower can talk directly to Antigravity / Gemini 2.0 via local hub + `agentapi`."""
    if not ANTIGRAVITY_DIRECT_HUB_ENABLED:
        return False
    cache = _running_direct_bridge_cache if require_running else _direct_bridge_cache
    if not os.environ.get('TATAI_TEST_GUARD_LOG'):
        # System bundle fallback is available only when neither path was supplied.
        key = (str(_resolve_gemini_home(gemini_home=gemini_home, home=home).absolute()),
               str(Path(home).absolute() if home is not None else Path.home().absolute()),
               _allow_system_bundles(gemini_home=gemini_home, home=home))
        with _direct_bridge_cache_lock:
            cached = cache.get(key)
            if cached is not None and time.monotonic() - cached[0] < _DIRECT_BRIDGE_CACHE_TTL:
                return cached[1]
    else:
        key = None
    available = False
    if resolve_direct_agentapi(gemini_home=gemini_home, home=home) is not None:
        if discover_local_hubs(gemini_home=gemini_home, home=home):
            available = True
        elif (not require_running and _allow_system_bundles(gemini_home=gemini_home, home=home)
              and _desktop_bundle_candidates(home=home)):
            available = True
    if key is not None:
        with _direct_bridge_cache_lock:
            cache.pop(key, None)
            cache[key] = (time.monotonic(), available)
            if len(cache) > _DIRECT_BRIDGE_CACHE_LIMIT:
                del cache[next(iter(cache))]
    return available


def antigravity_mid_turn_bridge_ready(board, *, probe_direct=True):
    """Check bridge availability before acquiring the board lock."""
    sidecar = getattr(board, 'antigravity_sidecar', None)
    return bool((sidecar and sidecar.is_connected()) or (probe_direct and direct_bridge_available()))


def antigravity_desktop_bridge_ready(board, native_id=None):
    """Check whether a native conversation can be continued through the running App."""
    if not isinstance(native_id, str) or not UUID_TEXT.fullmatch(native_id):
        return False
    if os.environ.get('TATAI_TEST_GUARD_LOG'):
        return False
    return direct_bridge_available(require_running=True) or antigravity_sidecar(board).is_connected()


def _presence_lock_is_held(lock_file):
    """Fast non-blocking check whether a conversation `.lock` file currently has an active file lock."""
    if sys.platform != 'darwin':
        return True
    import fcntl
    fd = None
    try:
        fd = os.open(str(lock_file), os.O_RDONLY)
        probe = struct.pack('qqi2h', 0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET)
        res = fcntl.fcntl(fd, fcntl.F_GETLK, probe)
        _start, _len, _pid, l_type, _whence = struct.unpack('qqi2h', res)
        return l_type != fcntl.F_UNLCK
    except OSError:
        return True
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def order_hubs_for_conversation(native_session_id, hubs, *, gemini_home=None, home=None, lsof_runner=None):
    """Put the exact hub daemon holding `presence/<conversation_id>.lock` first when multiple hubs run."""
    ordered = list(hubs or [])
    owners = _conversation_hub_owner_pids(native_session_id, ordered, gemini_home=gemini_home,
                                          home=home, lsof_runner=lsof_runner)
    return [h for h in ordered if h['pid'] in owners] + [h for h in ordered if h['pid'] not in owners]


def _conversation_hub_owner_pids(native_session_id, hubs, *, gemini_home=None, home=None, lsof_runner=None):
    ordered = list(hubs or [])
    if len(ordered) <= 1 or not isinstance(native_session_id, str):
        return set()
    conv_id = native_session_id.strip().lower()
    if not UUID_TEXT.fullmatch(conv_id):
        return set()
    g_home = _resolve_gemini_home(gemini_home=gemini_home, home=home)
    lock_file = g_home / 'antigravity' / 'presence' / f'{conv_id}.lock'
    try:
        if not lock_file.is_file() or lock_file.is_symlink():
            return set()
    except OSError:
        return set()
    if lsof_runner is None and not _presence_lock_is_held(lock_file):
        return set()

    pid_csv = ','.join(str(h['pid']) for h in ordered)
    cmd = ['/usr/sbin/lsof', '-a', '-p', pid_csv, '-t', '--', str(lock_file)]
    try:
        if lsof_runner is not None:
            proc = lsof_runner(cmd)
        else:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1.5)
        if getattr(proc, 'returncode', 0) != 0:
            return set()
        stdout = getattr(proc, 'stdout', '') or ''
    except (OSError, subprocess.SubprocessError):
        return set()

    owner_pids = set()
    for line in stdout.splitlines():
        token = line.strip()
        if token.isdigit():
            owner_pids.add(int(token))
    if not owner_pids:
        return set()
    return owner_pids


def sidecar_owns_conversation_hub(board, native_session_id, *, gemini_home=None, home=None, lsof_runner=None):
    """Reject only confirmed ownership by a different live desktop Hub."""
    port = antigravity_sidecar(board).sidecar_hub_port()
    if port is None:
        return True
    hubs = discover_local_hubs(gemini_home=gemini_home, home=home)
    if len(hubs) <= 1:
        return True
    owners = _conversation_hub_owner_pids(native_session_id, hubs, gemini_home=gemini_home,
                                          home=home, lsof_runner=lsof_runner)
    owner_hubs = [hub for hub in hubs if hub['pid'] in owners]
    return not owner_hubs or any(port in {hub.get('http_port'), hub.get('https_port')} for hub in owner_hubs)


_TARGET_PROJECT_MISMATCH_RE = re.compile(r'does not match target project_id\s+\\?"([^"\\]*)\\?"')


def _clean_base_env(source_env=None):
    """Strip inherited `ANTIGRAVITY_*` variables so Tower never leaks a foreign conversation/project context."""
    raw = os.environ if source_env is None else source_env
    return {k: v for k, v in raw.items() if not k.startswith('ANTIGRAVITY_')}


def resolve_project_id_for_cwd(cwd, *, gemini_home=None, home=None):
    """Find the registered Antigravity `projectId` matching `cwd` under `<gemini_home>/config/projects/*.json`."""
    if not isinstance(cwd, str) or not cwd.strip():
        return ''
    try:
        if cwd == chat_folder():
            return ''
        target_real = os.path.realpath(cwd)
    except OSError:
        return ''
    g_home = _resolve_gemini_home(gemini_home=gemini_home, home=home)
    projects_dir = g_home / 'config' / 'projects'
    try:
        if not projects_dir.is_dir() or projects_dir.is_symlink():
            return ''
        files = sorted(projects_dir.glob('*.json'))
    except OSError:
        return ''
    best_id = ''
    best_len = -1
    for path in files:
        try:
            if path.is_symlink() or path.stat().st_size > 512 * 1024:
                continue
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(data, dict) or data.get('sidecar'):
            continue
        pid = data.get('id')
        if not isinstance(pid, str) or not pid.strip():
            continue
        resources = ((data.get('projectResources') or {}).get('resources'))
        for res in (resources if isinstance(resources, list) else ()):
            if not isinstance(res, dict):
                continue
            uri = res.get('folderUri') if isinstance(res.get('folderUri'), str) else None
            if not uri:
                for kind in ('gitFolder', 'localFolder', 'folder'):
                    block = res.get(kind)
                    if isinstance(block, dict) and isinstance(block.get('folderUri'), str):
                        uri = block['folderUri']
                        break
            if not uri:
                continue
            folder = unquote(urlsplit(uri).path) if uri.startswith('file://') else uri
            if not os.path.isabs(folder):
                continue
            folder_real = os.path.realpath(folder)
            if target_real == folder_real or target_real.startswith(folder_real + os.sep):
                if len(folder_real) > best_len:
                    best_len = len(folder_real)
                    best_id = pid.strip()
    return best_id


def _extract_mismatched_target_project_id(stdout, stderr=''):
    """Extract `<target>` when `agentapi` fails with `does not match target project_id "<target>"`."""
    for text in (stdout, stderr):
        if not isinstance(text, str) or 'does not match target project_id' not in text:
            continue
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and isinstance(parsed.get('error'), str):
                m = _TARGET_PROJECT_MISMATCH_RE.search(parsed['error'])
                if m:
                    return m.group(1)
        except ValueError:
            pass
        m = _TARGET_PROJECT_MISMATCH_RE.search(text)
        if m:
            return m.group(1)
    return None


def excluded_launch_conv_ids(*, launch_id=None, root_session_id=None, texts=(), extra=()):
    """Collect lowercase UUIDs that must never be bound as a new Antigravity conversation ID."""
    excluded = set()
    for val in (launch_id, root_session_id):
        excluded.update(sidecar_worker.uuids_in_text(val))
    for text in (texts or ()):
        excluded.update(sidecar_worker.uuids_in_text(text))
    for item in (extra or ()):
        excluded.update(sidecar_worker.uuids_in_text(item))
    return excluded


def prune_phantom_antigravity_launches(sessions, *, has_transcript=None):
    """Identify provably phantom Antigravity launch rows created from mis-parsed UUIDs.

    Returns the set of phantom `session_id`s without mutating `sessions`.
    """
    if not isinstance(sessions, dict) or not sessions:
        return set()
    all_sids_lower = {str(sid).lower() for sid in sessions}
    by_launch = {}
    phantoms = set()

    def _has_disk(nid):
        if not callable(has_transcript) or not isinstance(nid, str) or not nid:
            return False
        try:
            return bool(has_transcript(nid))
        except Exception:
            return False

    for sid, row in sessions.items():
        if not isinstance(row, dict) or row.get('provider') != 'antigravity':
            continue
        if row.get('is_team_root'):
            continue
        lid = row.get('launch_id')
        nid = row.get('native_session_id')
        if isinstance(lid, str) and lid:
            lid_low = lid.lower()
            by_launch.setdefault(lid_low, []).append((sid, row))
            if isinstance(nid, str) and nid and nid.lower() == lid_low:
                phantoms.add(sid)
                continue
            if (
                row.get('created_by_board')
                and not row.get('last_event')
                and isinstance(nid, str)
                and nid
                and nid.lower() in all_sids_lower
                and nid.lower() != str(sid).lower()
                and not _has_disk(nid)
            ):
                phantoms.add(sid)

    for group in by_launch.values():
        if len(group) < 2:
            continue
        has_real = any(
            sid not in phantoms
            and (
                bool(row.get('last_event'))
                or row.get('status') == 'completed'
                or _has_disk(row.get('native_session_id'))
            )
            for sid, row in group
        )
        if not has_real:
            continue
        for sid, row in group:
            if sid in phantoms or row.get('is_team_root'):
                continue
            if (
                not row.get('last_event')
                and row.get('status') == 'running'
                and not _has_disk(row.get('native_session_id'))
            ):
                phantoms.add(sid)
    return phantoms


def run_direct_agentapi_job(
    job,
    *,
    gemini_home=None,
    home=None,
    wake_timeout=DIRECT_WAKE_TIMEOUT,
    timeout=DIRECT_AGENTAPI_TIMEOUT,
    run=subprocess.run,
    lsof_runner=None,
    lane=None,
    cancel_event=None,
):
    """Execute `send_message` or `new_conversation` directly against the owning local hub daemon."""
    job_id = job.get('job_id')
    base_cmd = resolve_direct_agentapi(gemini_home=gemini_home, home=home)
    if base_cmd is None:
        return {
            'job_id': job_id,
            'ok': False,
            'returncode': 127,
            'stdout': '',
            'stderr': 'agentapi command is not available',
            'conversation_id': None,
        }

    raw_lane = lane if lane is not None else (job.get('lane') if isinstance(job, dict) else None)
    if raw_lane is None and isinstance(job, dict) and (
        job.get('internal_team_step') or job.get('is_team_worker')
    ):
        raw_lane = concurrency.LANE_WORKER
    effective_lane = concurrency.normalize_lane(raw_lane, default=concurrency.LANE_PRIORITY)
    lease = None
    if not concurrency.antigravity_limiter().held_by_current_thread():
        # Align with Codex: use progress-aware queueing with at least 120s stall window (instead of
        # failing after 30s while earlier Antigravity turns are actively progressing).
        slot_timeout = max(120.0, float(timeout)) if (timeout is None or float(timeout) >= 10.0) else float(timeout)
        try:
            lease = concurrency.acquire_slot(
                'antigravity',
                lane=effective_lane,
                cancel_event=cancel_event,
                timeout=slot_timeout,
                progress_aware=True,
            )
        except concurrency.SlotCancelledError as exc:
            return {
                'job_id': job_id,
                'ok': False,
                'returncode': 130,
                'stdout': '',
                'stderr': str(exc),
                'conversation_id': None,
            }
        except concurrency.SlotTimeoutError as exc:
            return {
                'job_id': job_id,
                'ok': False,
                'returncode': 124,
                'stdout': '',
                'stderr': str(exc),
                'conversation_id': None,
            }
    try:
        return _run_direct_agentapi_job_unlocked(
            job,
            base_cmd=base_cmd,
            gemini_home=gemini_home,
            home=home,
            wake_timeout=wake_timeout,
            timeout=timeout,
            run=run,
            lsof_runner=lsof_runner,
        )
    finally:
        if lease is not None:
            lease.release()


def _run_direct_agentapi_job_unlocked(
    job,
    *,
    base_cmd,
    gemini_home=None,
    home=None,
    wake_timeout=DIRECT_WAKE_TIMEOUT,
    timeout=DIRECT_AGENTAPI_TIMEOUT,
    run=subprocess.run,
    lsof_runner=None,
):
    job_id = job.get('job_id')

    hubs = discover_local_hubs(gemini_home=gemini_home, home=home)
    if not hubs and wake_timeout > 0:
        wake_antigravity_app(force=True)
        deadline = time.monotonic() + float(wake_timeout)
        while time.monotonic() < deadline:
            time.sleep(0.25)
            hubs = discover_local_hubs(gemini_home=gemini_home, home=home)
            if hubs:
                break

    if not hubs:
        err = {
            'job_id': job_id,
            'ok': False,
            'returncode': 1,
            'stdout': '',
            'stderr': '未检测到正在运行的 Antigravity 桌面端服务，请先打开 Antigravity 桌面端后重试。',
            'conversation_id': None,
        }
        sidecar_worker.log_error(paths.DATA_DIR, job, err)
        return err

    ordered_hubs = order_hubs_for_conversation(
        job.get('native_session_id'),
        hubs,
        gemini_home=gemini_home,
        home=home,
        lsof_runner=lsof_runner,
    )
    clean_base = _clean_base_env()
    initial_project_id = job.get('project_id')
    if not isinstance(initial_project_id, str):
        initial_project_id = resolve_project_id_for_cwd(job.get('cwd'), gemini_home=gemini_home, home=home)
    job_cwd = job.get('cwd')
    exec_cwd = job_cwd if (isinstance(job_cwd, str) and os.path.isdir(job_cwd)) else tempfile.gettempdir()

    exec_job = dict(job)
    if exec_job.get('kind') == 'new_conversation' and initial_project_id:
        merged_excludes = list(exec_job.get('exclude_ids') or ())
        merged_excludes.append(initial_project_id)
        exec_job['exclude_ids'] = merged_excludes

    last_result = None
    for hub in ordered_hubs:
        child_env = {
            **clean_base,
            'ANTIGRAVITY_LS_ADDRESS': f"localhost:{hub['http_port']}",
            'ANTIGRAVITY_CSRF_TOKEN': hub['csrf_token'],
        }
        if initial_project_id:
            child_env['ANTIGRAVITY_PROJECT_ID'] = initial_project_id

        def _invoke(env_dict):
            def _runner(cmd, **kwargs):
                if run is subprocess.run:
                    kwargs.setdefault('cwd', exec_cwd)
                kwargs['env'] = env_dict
                return run(cmd, **kwargs)
            return sidecar_worker.execute_job(exec_job, base_cmd, True, run=_runner, timeout=timeout)

        result = _invoke(child_env)
        if result.get('ok'):
            return result

        target_pid = _extract_mismatched_target_project_id(
            result.get('stdout', ''), result.get('stderr', ''),
        )
        if target_pid is not None and target_pid != child_env.get('ANTIGRAVITY_PROJECT_ID', ''):
            retry_env = dict(child_env)
            if target_pid:
                retry_env['ANTIGRAVITY_PROJECT_ID'] = target_pid
            else:
                retry_env.pop('ANTIGRAVITY_PROJECT_ID', None)
            result = _invoke(retry_env)
            if result.get('ok'):
                return result

        last_result = result
        # Never retry `new_conversation` on a second hub after timeout: hub #1 may
        # have already created the conversation, which would spawn duplicates.
        if exec_job.get('kind') == 'new_conversation' and result.get('returncode') == 124:
            break

    if last_result is not None:
        sidecar_worker.log_error(paths.DATA_DIR, job, last_result)
        return last_result
    return {
        'job_id': job_id,
        'ok': False,
        'returncode': 1,
        'stdout': '',
        'stderr': 'agentapi execution failed',
        'conversation_id': None,
    }


def _bind_antigravity_app_launch(board, launch_id, conv_id, *, authoritative=False):
    """Bind an App new-conversation launch to its native Antigravity UUID.

    `authoritative=True` is reserved for Antigravity hooks and disk transcripts that
    matched our unique `launch_req_id`. Non-authoritative bindings (parsed from
    `agentapi` stdout/stderr) are rejected if `conv_id` matches `launch_id`, any
    excluded/prompt UUID, or an already-existing session, and can never overwrite an
    already-bound launch. When an authoritative binding later replaces a mismatched
    tentative binding for the same `launch_id`, the stale tentative row is cleaned up.
    """
    from tatai.core.board import remove_session_row
    if not launch_id or not isinstance(conv_id, str) or not UUID_TEXT.fullmatch(conv_id.lower()):
        return None
    conv_id = conv_id.lower()
    launch_id_low = str(launch_id).lower()
    if conv_id == launch_id_low:
        return None
    candidate_sid = session_hosts.canonical('antigravity', conv_id)
    with board.lock:
        info = antigravity_launches(board).get(launch_id)
        if not isinstance(info, dict):
            return None
        if not authoritative:
            existing_bound = info.get('session_id')
            if existing_bound:
                return existing_bound
            excluded = excluded_launch_conv_ids(
                launch_id=launch_id,
                root_session_id=info.get('team_root_session_id'),
                texts=(info.get('prompt'),),
                extra=info.get('excluded_conv_ids') or (),
            )
            if conv_id in excluded:
                return None
            if conv_id in board.sessions:
                return None
            existing_cand = board.sessions.get(candidate_sid)
            if isinstance(existing_cand, dict) and existing_cand.get('launch_id') != launch_id:
                return None
        root = info.get('cwd')
        title = info.get('title') or 'Antigravity 任务'
        prompt = info.get('prompt') or ''
        launch_req_id = info.get('launch_req_id')
        launch_model = info.get('model')
        dispatch_source = copy.deepcopy(info.get('dispatch_source'))
    sid = session_hosts.register('antigravity', conv_id, root)
    now = time.time()
    stale_tentative_sid = None
    with board.lock:
        info = antigravity_launches(board).get(launch_id)
        if not isinstance(info, dict):
            return None
        if not authoritative and info.get('session_id') and info.get('session_id') != sid:
            return info['session_id']
        if authoritative:
            prev_sid = info.get('session_id')
            was_auth = bool(info.get('bound_authoritative'))
            if prev_sid and prev_sid != sid and not was_auth:
                prev_task = board.sessions.get(prev_sid)
                if (
                    isinstance(prev_task, dict)
                    and prev_task.get('launch_id') == launch_id
                    and not prev_task.get('last_event')
                ):
                    remove_session_row(board.sessions, prev_sid, reason='antigravity_tentative_sid_rebound', source='antigravity.app._bind_antigravity_app_launch')
                    board.followups.pop(prev_sid, None)
                    stale_tentative_sid = prev_sid
        info['session_id'] = sid
        if authoritative:
            info['bound_authoritative'] = True
        excluded_sessions = getattr(board, 'excluded_sessions', None)
        if excluded_sessions is not None:
            excluded_sessions.discard(sid)
        existing = board.sessions.get(sid) or {}
        effective_cwd = root or existing.get('cwd')
        existing_title = existing.get('title')
        session_row = {
            **existing,
            'session_id': sid,
            'provider': 'antigravity',
            'native_session_id': conv_id,
            'title': existing_title if existing_title and existing_title != 'Antigravity 任务' else title,
            'cwd': effective_cwd,
            'project_name': Path(effective_cwd).name if effective_cwd else '本地任务',
            'created_at': existing.get('created_at') or now,
            'updated_at': now,
            'last_activity_at': now,
            'prompt_at': existing.get('prompt_at') or now,
            'turn_started_at': existing.get('turn_started_at') or now,
            'launch_id': launch_id,
            'status': existing.get('status') if existing.get('status') in {'running', 'completed'} and existing.get('last_event') == 'Stop' else 'running',
            'status_pending': False,
            'created_by_board': True,
            'observed_by_board': True,
            'origin': 'board',
            'endpoint': 'antigravity_app',
        }
        if launch_model and not session_row.get('model'):
            session_row['model'] = launch_model
        if info.get('is_team_worker'):
            session_row['is_team_worker'] = True
        board.sessions[sid] = session_row
        antigravity_stops(board).pop(sid, None)
        if sid not in board.followups:
            recovered = bool(info.get('worktree_recovered'))
            submitted_at = (
                existing.get('created_at') or info.get('created_at') or now
                if recovered else now
            )
            board.followups[sid] = {
                'provider': 'antigravity',
                'transport': 'app_sidecar',
                'status': 'completed' if session_row['status'] == 'completed' else 'running',
                'error': None,
                'approval': None,
                'updated_at': now,
                'submitted_at': submitted_at,
                'client_request_id': launch_req_id,
                'original_prompt': prompt,
                **({'internal_team_step': True} if info.get('is_team_worker') else {}),
                **({'restart_resumed': True} if recovered else {}),
            }
        if stale_tentative_sid:
            mark_deleted = getattr(board, 'mark_observed_deleted', None)
            if callable(mark_deleted):
                mark_deleted(stale_tentative_sid)
    persist_observed(board)
    try:
        set_session_dispatch_source(board, sid, dispatch_source)
    except (OSError, ValueError):
        pass
    return sid


def _restore_desktop_question_locked(board, sid, state, task, *, stopped):
    takeovers = antigravity_desktop_takeovers(board)
    takeover = takeovers.get(sid)
    if not takeover or takeover['request_id'] != state.get('client_request_id'):
        return False
    takeovers.pop(sid)
    if task is None or stopped or task.get('answered_desktop_question_step') != takeover['step_index']:
        return False
    task.pop('answered_desktop_question_step')
    task.update(desktop_awaiting_question=True, needs_input=True)
    return True


def apply_antigravity_job_result(board, job, result):
    """Apply completion of an Antigravity `send_message` or `new_conversation` job to `board`."""
    job_id = job.get('job_id')
    kind = job.get('kind')
    ok = bool(result.get('ok'))
    stdout = result.get('stdout') if isinstance(result.get('stdout'), str) else ''
    stderr = result.get('stderr') if isinstance(result.get('stderr'), str) else ''
    conv_id = result.get('conversation_id') if isinstance(result.get('conversation_id'), str) else None

    if kind == 'send_message':
        unsupported = not ok and (result.get('unsupported_send_model') or (job.get('model') and
            sidecar_worker.is_unsupported_send_model_error(stdout, stderr)))
        if unsupported:
            antigravity_sidecar(board).mark_send_model_unsupported(job.get('worker_id'))
        error_code = 'antigravity_send_model_unsupported' if unsupported else None
        sid = job.get('session_id')
        if not sid:
            return
        # Sidecar.enqueue has a fixed schema. The ID carries the marker through poll and completion.
        if job.get('mid_turn') or (isinstance(job_id, str) and job_id.startswith(_MID_TURN_JOB_PREFIX)):
            now = time.time()
            request_id = job.get('request_id')
            if ok:
                with board.lock:
                    task = board.sessions.get(sid)
                    state = board.followups.get(sid)
                    if task is not None:
                        task.update(updated_at=now, last_activity_at=now)
                        if state is None or state.get('status') != 'running':
                            task['mid_turn_sent_at'] = now
                            if request_id:
                                task['_mid_turn_request_id'] = request_id
                    if (
                        state is not None and state.get('status') == 'running'
                        and (state.get('submitted_at') or 0) <= (job.get('created_at') or now)
                    ):
                        if request_id:
                            request_ids = state.setdefault('mid_turn_request_ids', [])
                            if request_id not in request_ids:
                                request_ids.append(request_id)
                        state['mid_turn_sent_at'] = now
            if request_id:
                if ok:
                    followup_outbox.sync_from_followup(sid, request_id, status='running')
                else:
                    detail = (stderr or stdout or 'agentapi error').strip()[:240]
                    followup_outbox.sync_from_followup(
                        sid, request_id, status='failed', error=f'Antigravity 投递失败：{detail}',
                    )
            with board.events:
                board.event_seq += 1
                board.events.notify_all()
            return
        if ok:
            model = job.get('model')
            if model:
                from tatai.core import teams
                teams.record_worker_app_model(sid, model, sent_at=job['created_at'])
            now = time.time()
            sync_req = None
            notify = False
            with board.lock:
                state = board.followups.get(sid)
                if state and state.get('sidecar_job_id') == job_id and state.get('status') in {'starting', 'waiting_relay'}:
                    task = board.sessions.get(sid)
                    if task is not None:
                        task.pop('completed_at', None)
                        from tatai.core import team_orchestrator
                        if team_orchestrator.is_team_run_active(sid):
                            task.update(
                                status='running',
                                worker_status='running',
                                status_pending=False,
                                needs_input=False,
                                updated_at=now,
                                last_activity_at=now,
                            )
                        else:
                            task.update(
                                status='running',
                                status_pending=False,
                                needs_input=False,
                                prompt_at=now,
                                turn_started_at=now,
                                updated_at=now,
                                last_activity_at=now,
                            )
                    state.update(status='running', notice=None, error=None, error_code=None, updated_at=now)
                    sync_req = state.get('client_request_id')
                    notify = True
            if sync_req:
                followup_outbox.sync_from_followup(sid, sync_req, status='running')
            if notify:
                with board.events:
                    board.event_seq += 1
                    board.events.notify_all()
        else:
            err_detail = (stderr or stdout or 'agentapi error').strip()[:240]
            stopped_already = False
            matches = False
            restore_question = False
            with board.lock:
                state = board.followups.get(sid)
                task = board.sessions.get(sid)
                if (state and state.get('sidecar_job_id') == job_id
                        and state.get('status') in {'starting', 'waiting_relay', 'running'}
                        and not state.get('stopped')):
                    matches = True
                    stopped_already = (
                        sid in antigravity_stops(board)
                        or bool(task and task.get('last_event') == 'board_stopped')
                    )
                    restore_question = _restore_desktop_question_locked(
                        board, sid, state, task, stopped=stopped_already,
                    )
            if matches:
                if stopped_already:
                    board.update_followup(sid, status='failed', stopped=True, error='这条追问已在看板上停止，没有执行完')
                else:
                    board.update_followup(sid, status='failed', error=f'Antigravity 投递失败：{err_detail}',
                                          _preserve_task_status=restore_question, error_code=error_code)
    elif kind == 'new_conversation':
        if ok and conv_id and UUID_TEXT.fullmatch(conv_id.lower()):
            _bind_antigravity_app_launch(board, job.get('launch_id'), conv_id.lower(), authoritative=False)


def start_direct_antigravity_send(
    board,
    *,
    job_id,
    session_id,
    native_session_id,
    prompt,
    cwd=None,
    request_id=None,
    now=None,
    lane=None,
):
    """Run a direct local-hub `send_message` on a background thread without exposing it to Sidecar polling."""
    job = {
        'job_id': job_id,
        'kind': 'send_message',
        'session_id': session_id,
        'native_session_id': native_session_id,
        'prompt': prompt,
        'cwd': cwd,
        'request_id': request_id,
        'created_at': time.time() if now is None else float(now),
    }
    if lane is not None:
        job['lane'] = concurrency.normalize_lane(lane, default=concurrency.LANE_PRIORITY)

    def _worker():
        result = run_direct_agentapi_job(job)
        apply_antigravity_job_result(board, job, result)

    threading.Thread(
        target=_worker,
        daemon=True,
        name=f"agy-direct-{str(job_id)[:12]}",
    ).start()
    return job


def dispatch_antigravity_sidecar_followup(board, session_id, spec):
    """Dispatch a prepared Antigravity follow-up spec to the Desktop App via direct hub or Sidecar fallback."""
    model = spec.get('team_step_model')
    if model is not None and (not isinstance(model, str) or not sidecar_worker.MODEL_RE.fullmatch(model)):
        raise ValueError('不支持的 Antigravity 模型名称')
    # Resuming with an explicit model requires agentapi's sidecar-only --as-user mode.
    direct = model is None and direct_bridge_available()
    sidecar = antigravity_sidecar(board)
    connected = True if direct else sidecar.is_connected()
    job_id = 'sc_' + secrets.token_hex(8)
    now = time.time()
    request_id = spec['request_id']
    stage = spec.get('stage')
    clean_prompt = spec.get('clean_prompt') or editable_prompt(spec.get('raw_prompt') or spec['prompt']) or ''
    saved_images = [str(p) for p in (spec.get('image_paths') or [])]
    status = 'starting' if connected else 'waiting_relay'
    notice = None if connected else '正在连接 Antigravity 桌面端桥接…'
    is_team_step = bool(
        spec.get('internal_team_step')
        or (isinstance(request_id, str) and request_id.startswith('team_') and not request_id.startswith('team_req_'))
    )
    effective_lane = concurrency.normalize_lane(
        spec.get('lane'),
        default=concurrency.LANE_WORKER if is_team_step else concurrency.LANE_PRIORITY,
    )
    with board.lock:
        task = board.sessions.get(session_id)
        if not task:
            raise RuntimeError('任务未被看板收录')
        antigravity_stops(board).pop(session_id, None)
        if task.get('last_event') == 'board_stopped':
            task.pop('last_event', None)
        native_id = task.get('native_session_id') or session_id
        task_cwd = task.get('cwd')
        _set_followup_state(board, session_id, {
            'provider': 'antigravity',
            'transport': 'app_sidecar',
            'sidecar_job_id': job_id,
            'status': status,
            'notice': notice,
            'error': None,
            'approval': None,
            'updated_at': now,
            'submitted_at': now,
            'client_request_id': request_id,
            'confirmation_stage': stage,
            'confirmation_pending': False,
            'original_prompt': clean_prompt,
            'model': model,
            'effort': spec.get('effort') if model else None,
            'image_paths': saved_images,
            **({'internal_team_step': True} if is_team_step else {}),
            **({'guest_tool_policy': spec['guest_tool_policy']} if spec.get('guest_tool_policy') else {}),
            **({'workflow_read_only': True} if spec.get('workflow_read_only') else {}),
            **({'guest_name': spec['guest_name']} if spec.get('guest_name') else {}),
        })
    followup_outbox.sync_from_followup(session_id, request_id, status=status)
    if direct:
        return start_direct_antigravity_send(
            board,
            job_id=job_id,
            session_id=session_id,
            native_session_id=native_id,
            prompt=spec['prompt'],
            cwd=task_cwd,
            request_id=request_id,
            now=now,
            lane=effective_lane,
        )
    job = sidecar.enqueue(
        'send_message',
        job_id=job_id,
        session_id=session_id,
        native_session_id=native_id,
        prompt=spec['prompt'],
        model=model,
        request_id=request_id,
        now=now,
    )
    if not connected:
        wake_antigravity_app_async()
    return job


def send_antigravity_mid_turn_followup(board, session_id, spec) -> dict:
    """Send an additional message to a running Antigravity desktop conversation."""
    from tatai.core.mid_turn import antigravity_supports_mid_turn_followup

    model = spec.get('team_step_model')
    if model is not None and (not isinstance(model, str) or not sidecar_worker.MODEL_RE.fullmatch(model)):
        raise ValueError('不支持的 Antigravity 模型名称')
    sidecar = antigravity_sidecar(board)
    if model is not None and not sidecar.supports_send_model():
        model = None
    mode = get_antigravity_transport_mode()
    with board.lock:
        task = board.sessions.get(session_id)
        if not task or task.get('provider') != 'antigravity':
            raise ValueError('目标会话不是看板中的 Antigravity 会话')
        if not antigravity_supports_mid_turn_followup(
            board, session_id, task=task, antigravity_mode=mode, bridge_ready=True,
        ):
            raise RuntimeError('Antigravity 当前回合无法直接接收追问')
        native_id = task.get('native_session_id') or session_id
        cwd = task.get('cwd')
    if model is not None and not sidecar_owns_conversation_hub(board, native_id):
        model = None

    job = {
        'job_id': _MID_TURN_JOB_PREFIX + secrets.token_hex(8),
        'kind': 'send_message',
        'session_id': session_id,
        'native_session_id': native_id,
        'prompt': spec['prompt'],
        'request_id': spec['request_id'],
        'created_at': time.time(),
        'mid_turn': True,
        'lane': concurrency.LANE_PRIORITY,
    }
    if model is None and direct_bridge_available():
        job['cwd'] = cwd
        try:
            result = run_direct_agentapi_job(job)
        except OSError as exc:
            raise RuntimeError(f'Antigravity 投递失败：{exc}') from exc
        if not result.get('ok'):
            detail = str(result.get('stderr') or result.get('stdout') or 'agentapi error').strip()[:240]
            raise RuntimeError(f'Antigravity 投递失败：{detail}')
        apply_antigravity_job_result(board, job, result)
        transport = 'direct'
    else:
        sidecar = antigravity_sidecar(board)
        if not sidecar.is_connected():
            raise RuntimeError('Antigravity 桌面桥接未连接')
        sidecar.enqueue(
            'send_message',
            job_id=job['job_id'],
            session_id=session_id,
            native_session_id=native_id,
            prompt=job['prompt'],
            model=model,
            request_id=job['request_id'],
            now=job['created_at'],
        )
        transport = 'sidecar'
    return {'ok': True, 'job_id': job['job_id'], 'transport': transport}


def expire_stale_sidecar_jobs(board, now=None):
    """Fail unclaimed send_message Sidecar jobs older than SIDE_CAR_CLAIM_TIMEOUT."""
    sidecar = antigravity_sidecar(board)
    expired = sidecar.expire_unclaimed_send_jobs(SIDE_CAR_CLAIM_TIMEOUT, now=now)
    failed = 0
    for job in expired:
        sid = job.get('session_id')
        job_id = job.get('job_id')
        if not sid:
            continue
        if isinstance(job_id, str) and job_id.startswith(_MID_TURN_JOB_PREFIX):
            apply_antigravity_job_result(board, job, {'ok': False, 'stderr': 'Antigravity 桌面桥接未接收任务'})
            failed += 1
            continue
        with board.lock:
            state = board.followups.get(sid)
            if not state or state.get('sidecar_job_id') != job_id or state.get('status') not in {'starting', 'waiting_relay'}:
                continue
            task = board.sessions.get(sid)
            stopped = bool(
                state.get('stopped') or sid in antigravity_stops(board)
                or (task and task.get('last_event') == 'board_stopped')
            )
            restore_question = _restore_desktop_question_locked(board, sid, state, task, stopped=stopped)
        board.update_followup(
            sid,
            status='failed',
            error=(
                'Antigravity 桌面桥接未连接：请打开 Antigravity 桌面端，在左侧 Automations 面板启用「'
                + identity.ANTIGRAVITY_SIDECAR_TITLE + '」后点击重试。'
            ),
            _preserve_task_status=restore_question,
        )
        failed += 1
    return failed


_bg_archive_lock = threading.Lock()
_ARCHIVED_BG_CONVERSATIONS = {}
_ARCHIVING_BG_INFLIGHT = {}
_UNARCHIVING_BG_INFLIGHT = set()
_UNARCHIVE_BG_ATTEMPTED_AT = {}
_MAX_ARCHIVED_BG_CACHE = 512
_ARCHIVE_RPC_ANNOTATIONS_PATH = '/exa.language_server_pb.LanguageServerService/UpdateConversationAnnotations'
_ARCHIVE_RPC_PATHS = (
    _ARCHIVE_RPC_ANNOTATIONS_PATH,
    '/product.v1.ConversationService/UpdateConversation',
    '/jetski.product.v1.ConversationService/UpdateConversation',
)
_ARCHIVE_RPC_PATH_BY_PORT = {}
_ARCHIVE_AUTH_VERIFIED = {}
_ARCHIVE_AUTH_BLOCKED_UNTIL = {}
_ARCHIVE_AUTH_COOLDOWN = 300.0
_ARCHIVE_WARN_LAST_AT = {}
_ARCHIVE_WARN_INTERVAL = 60.0


def _discover_all_daemon_hubs(*, gemini_home=None, home=None, preferred_port=None):
    """Discover live Antigravity Language Server HTTP hubs across desktop/IDE/CLI daemon dirs."""
    if gemini_home is None and home is None and os.environ.get('TATAI_TEST_GUARD_LOG'):
        return []
    if not ANTIGRAVITY_DIRECT_HUB_ENABLED:
        return []
    g_home = _resolve_gemini_home(gemini_home=gemini_home, home=home)
    found = []
    seen_ports = set()
    for app_name in ('antigravity', 'antigravity-ide', 'antigravity-cli'):
        daemon_dir = g_home / app_name / 'daemon'
        try:
            if not daemon_dir.is_dir() or daemon_dir.is_symlink():
                continue
            hub_files = sorted(daemon_dir.glob('hub_*.json'))
        except OSError:
            continue
        for path in hub_files:
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                st = path.stat()
                payload = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            pid = payload.get('pid')
            http_port = payload.get('httpPort')
            csrf_token = payload.get('csrfToken')
            if (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1
                    or not isinstance(http_port, int) or isinstance(http_port, bool) or not (1 <= http_port <= 65535)
                    or not isinstance(csrf_token, str) or not csrf_token.strip()):
                continue
            if http_port in seen_ports or not _pid_is_alive(pid):
                continue
            seen_ports.add(http_port)
            found.append({
                'http_port': http_port,
                'csrf_token': csrf_token.strip(),
                'mtime': float(st.st_mtime),
            })
    found.sort(key=lambda h: (0 if preferred_port and h['http_port'] == preferred_port else 1, -h['mtime']))
    return found


def cancel_antigravity_invocation(
    native_id,
    *,
    preferred_port=None,
    gemini_home=None,
    home=None,
    timeout=2.5,
    urlopen=None,
):
    """Ask Antigravity's local Language Server hub to cancel an active invocation immediately."""
    if not isinstance(native_id, str) or not UUID_TEXT.fullmatch(native_id.strip()):
        return False
    if not ANTIGRAVITY_DIRECT_HUB_ENABLED:
        return False
    if gemini_home is None and home is None and urlopen is None and os.environ.get('TATAI_TEST_GUARD_LOG'):
        return False
    conv_id = native_id.strip().lower()
    hubs = order_hubs_for_conversation(
        conv_id,
        discover_local_hubs(gemini_home=gemini_home, home=home),
        gemini_home=gemini_home,
        home=home,
    )
    seen_ports = {h.get('http_port') for h in hubs if isinstance(h, dict)}
    for extra in _discover_all_daemon_hubs(gemini_home=gemini_home, home=home, preferred_port=preferred_port):
        if extra['http_port'] not in seen_ports:
            seen_ports.add(extra['http_port'])
            hubs.append(extra)
    if not hubs:
        return False
    from urllib import request as urllib_request
    if urlopen is None:
        urlopen = urllib_request.urlopen
    body = json.dumps({'cascadeId': conv_id}).encode('utf-8')
    for hub in hubs:
        http_port = hub.get('http_port')
        csrf_token = (hub.get('csrf_token') or '').strip()
        if not http_port or not csrf_token:
            continue
        req = urllib_request.Request(
            f'http://127.0.0.1:{http_port}/exa.language_server_pb.LanguageServerService/CancelCascadeInvocation',
            data=body,
            headers={
                'Content-Type': 'application/json',
                'Connect-Protocol-Version': '1',
                'x-codeium-csrf-token': csrf_token,
                'x-antigravity-csrf-token': csrf_token,
            },
            method='POST',
        )
        try:
            with urlopen(req, timeout=timeout) as resp:
                if 200 <= getattr(resp, 'status', 200) < 300:
                    return True
        except Exception as exc:
            logging.getLogger(__name__).warning(
                'CancelCascadeInvocation failed for %s on hub port %s: %s',
                conv_id,
                http_port,
                exc,
            )
            continue
    return False


def _ordered_archive_paths(http_port):
    with _bg_archive_lock:
        cached = _ARCHIVE_RPC_PATH_BY_PORT.get(http_port)
    if cached in _ARCHIVE_RPC_PATHS:
        return (cached, *(p for p in _ARCHIVE_RPC_PATHS if p != cached))
    return _ARCHIVE_RPC_PATHS


def _remember_archive_path(http_port, rpc_path):
    with _bg_archive_lock:
        if http_port not in _ARCHIVE_RPC_PATH_BY_PORT and len(_ARCHIVE_RPC_PATH_BY_PORT) >= _MAX_ARCHIVED_BG_CACHE:
            _ARCHIVE_RPC_PATH_BY_PORT.pop(next(iter(_ARCHIVE_RPC_PATH_BY_PORT)), None)
        _ARCHIVE_RPC_PATH_BY_PORT[http_port] = rpc_path


def _warn_archive_failure(native_id, archived, hub_count, detail):
    now = time.monotonic()
    key = (native_id, bool(archived))
    with _bg_archive_lock:
        last_at = _ARCHIVE_WARN_LAST_AT.get(key)
        if last_at is not None and now - last_at < _ARCHIVE_WARN_INTERVAL:
            return
        if key not in _ARCHIVE_WARN_LAST_AT and len(_ARCHIVE_WARN_LAST_AT) >= _MAX_ARCHIVED_BG_CACHE:
            _ARCHIVE_WARN_LAST_AT.pop(next(iter(_ARCHIVE_WARN_LAST_AT)), None)
        _ARCHIVE_WARN_LAST_AT[key] = now
    logging.getLogger(__name__).warning(
        'UpdateConversation(archived=%s) failed for %s across %d hub(s): %s',
        bool(archived),
        native_id,
        hub_count,
        detail,
    )


def _archive_request_body(rpc_path, native_id, archived):
    if rpc_path == _ARCHIVE_RPC_ANNOTATIONS_PATH:
        return json.dumps({
            'cascadeId': native_id,
            'annotations': {'archived': bool(archived)},
            'mergeAnnotations': True,
        }).encode('utf-8')
    return json.dumps({
        'conversationId': native_id,
        'annotations': {'archived': bool(archived)},
    }).encode('utf-8')


def _is_hub_auth_blocked(http_port, csrf_token, *, now=None):
    ts = time.monotonic() if now is None else float(now)
    key = (http_port, csrf_token)
    with _bg_archive_lock:
        until = _ARCHIVE_AUTH_BLOCKED_UNTIL.get(key)
        if until is None:
            return False
        if ts < until:
            return True
        _ARCHIVE_AUTH_BLOCKED_UNTIL.pop(key, None)
        return False


def _trip_hub_auth_block(http_port, csrf_token, detail, *, now=None):
    ts = time.monotonic() if now is None else float(now)
    key = (http_port, csrf_token)
    with _bg_archive_lock:
        prev_until = _ARCHIVE_AUTH_BLOCKED_UNTIL.get(key, 0.0)
        already_blocked = ts < prev_until
        if key not in _ARCHIVE_AUTH_BLOCKED_UNTIL and len(_ARCHIVE_AUTH_BLOCKED_UNTIL) >= _MAX_ARCHIVED_BG_CACHE:
            _ARCHIVE_AUTH_BLOCKED_UNTIL.pop(next(iter(_ARCHIVE_AUTH_BLOCKED_UNTIL)), None)
        _ARCHIVE_AUTH_BLOCKED_UNTIL[key] = ts + _ARCHIVE_AUTH_COOLDOWN
    if not already_blocked:
        logging.getLogger(__name__).warning(
            'Antigravity archive RPC auth rejected on hub port %s; pausing archive retries for %.0fs (%s)',
            http_port,
            _ARCHIVE_AUTH_COOLDOWN,
            detail,
        )


def _remember_archive_auth_verified(http_port, csrf_token):
    key = (http_port, csrf_token)
    with _bg_archive_lock:
        if key not in _ARCHIVE_AUTH_VERIFIED and len(_ARCHIVE_AUTH_VERIFIED) >= _MAX_ARCHIVED_BG_CACHE:
            _ARCHIVE_AUTH_VERIFIED.pop(next(iter(_ARCHIVE_AUTH_VERIFIED)), None)
        _ARCHIVE_AUTH_VERIFIED[key] = True


def _is_archive_auth_verified(http_port, csrf_token):
    with _bg_archive_lock:
        return (http_port, csrf_token) in _ARCHIVE_AUTH_VERIFIED


def _is_conversation_active_for_archive(native_id, *, gemini_home=None):
    """True when archiving `native_id` now could cancel an active Antigravity cascade.

    Antigravity Language Server automatically calls CancelCascade(kill_background_tasks=true)
    whenever UpdateConversationAnnotations(archived=True) is sent, so archiving must be
    deferred until the conversation is confirmed idle.
    """
    cid = native_id.strip().lower()
    try:
        from tatai.core import final_gate
        if final_gate.is_app_gate_conversation(cid):
            return True
    except Exception:
        pass
    try:
        status = antigravity_sessions.probe_conversation_status(cid, gemini_home=gemini_home)
    except Exception:
        return False
    if not isinstance(status, dict):
        return False
    if status.get('running') or status.get('tail_awaiting_reply') or status.get('status_unknown'):
        return True
    if status.get('known') and not status.get('idle'):
        return True
    return False


def _clear_hub_auth_block(http_port, csrf_token):
    with _bg_archive_lock:
        _ARCHIVE_AUTH_BLOCKED_UNTIL.pop((http_port, csrf_token), None)


def is_archive_auth_blocked(*, gemini_home=None, preferred_port=None):
    """True when live daemon hub(s) exist and every one is currently in 401/403 archive cooldown."""
    hubs = _discover_all_daemon_hubs(gemini_home=gemini_home, preferred_port=preferred_port)
    valid = [
        (h.get('http_port'), (h.get('csrf_token') or '').strip())
        for h in hubs
        if h.get('http_port') and (h.get('csrf_token') or '').strip()
    ]
    if not valid:
        return False
    now = time.monotonic()
    return all(_is_hub_auth_blocked(port, tok, now=now) for port, tok in valid)


def _update_conversation_archive(native_id, archived, *, preferred_port, gemini_home, timeout):
    import socket
    from urllib import error as urllib_error
    from urllib import request as urllib_request

    hubs = _discover_all_daemon_hubs(gemini_home=gemini_home, preferred_port=preferred_port)
    if not hubs:
        return False
    attempted_hubs = 0
    non_auth_failed_hubs = 0
    last_error = None
    for hub in hubs:
        http_port = hub.get('http_port')
        csrf_token = (hub.get('csrf_token') or '').strip()
        if not http_port or not csrf_token:
            continue
        if _is_hub_auth_blocked(http_port, csrf_token):
            continue
        attempted_hubs += 1
        headers = {
            'Content-Type': 'application/json',
            'Connect-Protocol-Version': '1',
            'x-codeium-csrf-token': csrf_token,
            'x-antigravity-csrf-token': csrf_token,
        }
        hub_statuses = []
        hub_last_error = None
        not_found_conversation = False
        for rpc_path in _ordered_archive_paths(http_port):
            body = _archive_request_body(rpc_path, native_id, archived)
            req = urllib_request.Request(
                f'http://127.0.0.1:{http_port}{rpc_path}',
                data=body,
                headers=headers,
                method='POST',
            )
            try:
                with urllib_request.urlopen(req, timeout=timeout) as resp:
                    status = getattr(resp, 'status', 200)
                    if 200 <= status < 300:
                        _clear_hub_auth_block(http_port, csrf_token)
                        _remember_archive_auth_verified(http_port, csrf_token)
                        _remember_archive_path(http_port, rpc_path)
                        return True
                    hub_statuses.append(status)
                    hub_last_error = f'port={http_port} path={rpc_path} status={status}'
                    last_error = hub_last_error
            except Exception as exc:
                err_body = ''
                if isinstance(exc, urllib_error.HTTPError):
                    hub_statuses.append(exc.code)
                    hub_last_error = f'port={http_port} path={rpc_path} status={exc.code} error={exc}'
                    last_error = hub_last_error
                    try:
                        raw_err = exc.read(512)
                        err_body = raw_err.decode('utf-8', 'replace').lower() if isinstance(raw_err, (bytes, bytearray)) else str(raw_err or '').lower()
                    except Exception:
                        err_body = ''
                    try:
                        exc.close()
                    except Exception:
                        pass
                else:
                    hub_statuses.append(None)
                    hub_last_error = f'port={http_port} path={rpc_path} error={exc}'
                    last_error = hub_last_error
                if (
                    rpc_path == _ARCHIVE_RPC_ANNOTATIONS_PATH
                    and hub_statuses[-1] == 404
                    and 'not_found' in err_body
                    and 'unimplemented' not in err_body
                ):
                    not_found_conversation = True
                    break
                reason = getattr(exc, 'reason', None)
                if isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(reason, (TimeoutError, socket.timeout)):
                    break
                continue
        primary_auth_rejected = bool(hub_statuses and hub_statuses[0] in {401, 403})
        unverified_auth_rejected = (
            not not_found_conversation
            and not _is_archive_auth_verified(http_port, csrf_token)
            and bool(hub_statuses)
            and any(code in {401, 403} for code in hub_statuses)
            and all(code in {401, 403, 404} for code in hub_statuses)
        )
        if primary_auth_rejected or unverified_auth_rejected:
            _trip_hub_auth_block(http_port, csrf_token, hub_last_error or 'HTTP 401/403')
        else:
            non_auth_failed_hubs += 1
    if non_auth_failed_hubs > 0:
        _warn_archive_failure(native_id, archived, attempted_hubs, last_error or 'unknown error')
    return False


def hide_background_conversation(native_id, *, preferred_port=None, gemini_home=None, timeout=1.5, force=False):
    """Archive a headless background extractor/probe or team-worker conversation in Antigravity so it stays out of the sidebar."""
    if not isinstance(native_id, str) or not UUID_TEXT.fullmatch(native_id):
        return False
    now = time.monotonic()
    with _bg_archive_lock:
        if native_id in _UNARCHIVING_BG_INFLIGHT:
            return False
        if not force and native_id in _ARCHIVED_BG_CONVERSATIONS:
            return True
        inflight_at = _ARCHIVING_BG_INFLIGHT.get(native_id, 0.0)
        if now - inflight_at < 0.3:
            return False
        _ARCHIVING_BG_INFLIGHT[native_id] = now

    try:
        try:
            already_archived = antigravity_sessions.is_conversation_archived(native_id, gemini_home=gemini_home)
        except Exception:
            already_archived = False
        if already_archived:
            with _bg_archive_lock:
                if len(_ARCHIVED_BG_CONVERSATIONS) >= _MAX_ARCHIVED_BG_CACHE:
                    _ARCHIVED_BG_CONVERSATIONS.pop(next(iter(_ARCHIVED_BG_CONVERSATIONS)), None)
                _ARCHIVED_BG_CONVERSATIONS[native_id] = True
            return True
        if _is_conversation_active_for_archive(native_id, gemini_home=gemini_home):
            return False
        if not _update_conversation_archive(
            native_id, True, preferred_port=preferred_port, gemini_home=gemini_home, timeout=timeout,
        ):
            return False
        with _bg_archive_lock:
            if len(_ARCHIVED_BG_CONVERSATIONS) >= _MAX_ARCHIVED_BG_CACHE:
                _ARCHIVED_BG_CONVERSATIONS.pop(next(iter(_ARCHIVED_BG_CONVERSATIONS)), None)
            _ARCHIVED_BG_CONVERSATIONS[native_id] = True
        return True
    finally:
        with _bg_archive_lock:
            _ARCHIVING_BG_INFLIGHT.pop(native_id, None)


def schedule_hide_background_conversation(native_id, *, preferred_port=None, gemini_home=None, force=False):
    """Non-blocking wrapper to archive an ignored background or team-worker conversation on Antigravity's local LS."""
    if not isinstance(native_id, str) or not UUID_TEXT.fullmatch(native_id):
        return
    with _bg_archive_lock:
        if native_id in _UNARCHIVING_BG_INFLIGHT:
            return
        if not force and native_id in _ARCHIVED_BG_CONVERSATIONS:
            return
        if time.monotonic() - _ARCHIVING_BG_INFLIGHT.get(native_id, 0.0) < 0.3:
            return
    threading.Thread(
        target=hide_background_conversation,
        args=(native_id,),
        kwargs={'preferred_port': preferred_port, 'gemini_home': gemini_home, 'force': force},
        daemon=True,
    ).start()


def unhide_background_conversation(native_id, *, preferred_port=None, gemini_home=None, timeout=1.5):
    """Make a conversation with a pending native question visible in the App."""
    if not isinstance(native_id, str) or not UUID_TEXT.fullmatch(native_id):
        return False
    if not _update_conversation_archive(
        native_id, False, preferred_port=preferred_port, gemini_home=gemini_home, timeout=timeout,
    ):
        return False
    with _bg_archive_lock:
        _ARCHIVED_BG_CONVERSATIONS.pop(native_id, None)
    return True


def schedule_unhide_background_conversation(native_id, *, preferred_port=None, gemini_home=None, timeout=1.5):
    if gemini_home is None and os.environ.get('TATAI_TEST_GUARD_LOG'):
        return
    if not isinstance(native_id, str) or not UUID_TEXT.fullmatch(native_id):
        return
    now = time.monotonic()
    with _bg_archive_lock:
        if native_id in _UNARCHIVING_BG_INFLIGHT or native_id in _ARCHIVING_BG_INFLIGHT:
            return
        last_attempt = _UNARCHIVE_BG_ATTEMPTED_AT.get(native_id)
        if last_attempt is not None and now - last_attempt < 2.0:
            return
        if len(_UNARCHIVE_BG_ATTEMPTED_AT) >= _MAX_ARCHIVED_BG_CACHE:
            _UNARCHIVE_BG_ATTEMPTED_AT.pop(next(iter(_UNARCHIVE_BG_ATTEMPTED_AT)))
        _UNARCHIVE_BG_ATTEMPTED_AT[native_id] = now
        _UNARCHIVING_BG_INFLIGHT.add(native_id)

    def unhide():
        try:
            unhide_background_conversation(
                native_id, preferred_port=preferred_port, gemini_home=gemini_home, timeout=timeout,
            )
        finally:
            with _bg_archive_lock:
                _UNARCHIVING_BG_INFLIGHT.discard(native_id)

    try:
        threading.Thread(target=unhide, daemon=True).start()
    except RuntimeError:
        with _bg_archive_lock:
            _UNARCHIVING_BG_INFLIGHT.discard(native_id)
